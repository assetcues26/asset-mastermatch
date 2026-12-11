"""Orchestrate embed → Pinecone → LLM select for one or many assets."""

from __future__ import annotations

import logging
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import azure.functions as func

from asset_master_match.core.config import (
    BATCH_DEADLINE_SEC,
    EMBED_DESCRIPTION_MAX_LENGTH,
    ENABLE_LLM_REVIEW,
    ENABLE_MATCH_DEBUG_LOG,
    ENABLE_SUBCATEGORY_GENERATION,
    MAX_ASSET_DESCRIPTION_LENGTH,
    MAX_ASSET_NAME_LENGTH,
    MAX_ASSETS_PER_REQUEST,
    MAX_EMBED_QUERY_LENGTH,
    MAX_MAKE_MODEL_LENGTH,
    MAX_PARALLEL_ITEMS,
    MAX_PROMPT_FIELD_LENGTH,
    MIN_MATCH_SCORE,
    PINECONE_TOP_K,
    USE_COMBINED_EMBED_QUERY,
)
from asset_master_match.core.far_rules import (
    extract_uom_from_asset,
    resolve_asset_tracking,
    resolve_split_flag,
)
from asset_master_match.prompts.builders import (
    build_make_and_model_prompt,
    build_model_only_prompt,
    build_select_candidate_prompt,
    build_wipe_master_prompt,
)
from asset_master_match.services.gemini_service import (
    generate_embedding,
    generate_embeddings,
    generate_json,
)
from asset_master_match.services.pending_suggestions import (
    PendingSuggestion,
    get_pending_store,
    make_suggestion_key,
)
from asset_master_match.services.pinecone_service import (
    query_masterdata,
    row_matches_hierarchy_scope,
)
from asset_master_match.utils.debug_match_log import maybe_log_match
from asset_master_match.utils.helpers import (
    build_embed_query,
    clean_description_for_embed,
    hierarchy_labels_match,
    normalize_hierarchy_label,
    normalize_text,
    safe_str,
    sanitize_make_model,
    sanitize_prompt_field,
    singularize_hierarchy_token,
    texts_match,
    to_int_or_none,
)

INPUT_ECHO_KEYS = (
    "AcquisitionDate",
    "AssetNumber",
    "SubNumber",
    "AssetName",
    "AssetDescription",
    "AssetType",
    "PlantLocation",
    "AssetClass",
    "AssetClassId",
    "Category",
    "CategoryId",
    "SubCategory",
    "SubCategoryId",
    "Cost",
    "Count",
    "GenerationConfig",
)

# Pass-through identifiers returned on every row as-is (null when omitted).
_ASSET_ID_COMPACT_ALIASES = frozenset({"assetid"})
_STAGING_ID_COMPACT_ALIASES = frozenset({"stagingid", "staggingid"})
_ALL_PASSTHROUGH_ID_ALIASES = _ASSET_ID_COMPACT_ALIASES | _STAGING_ID_COMPACT_ALIASES

MSG_FALLBACK_INDEX = "fallback_index"
MSG_ASSET_NAME_REQUIRED = "AssetName is required"
MSG_ASSET_NAME_TOO_LONG = "AssetName exceeds maximum length"
MSG_ASSET_CLASS_ID_REQUIRED = "AssetClassId is required"
MSG_ASSET_CLASS_ID_INVALID = "AssetClassId must be a whole number"
MSG_CATEGORY_REQUIRED_WITH_SUBCATEGORY = (
    "Category (or CategoryId) is required when SubCategory is sent"
)
MSG_GENERATION_CONFIG_REQUIRED = "GenerationConfig is required (Y or N)"
MSG_GENERATION_CONFIG_INVALID = "GenerationConfig must be Y or N"
MSG_NEW_MASTER_FLAG_INVALID = "NewMasterCreationAllowed must be Y or N"
MSG_GENERATION_DISABLED = "GenerationConfig is N; generation skipped"
MSG_NO_CANDIDATES = "No master data candidates found"
MSG_NO_ACCEPTABLE_MATCH = "No acceptable master match"
MSG_EMBED_FAILED = "Failed to embed AssetName"
MSG_EMBED_UNAVAILABLE = "Embedding service unavailable"
MSG_EMBED_ERROR = "Embedding service error"
MSG_PINECONE_UNAVAILABLE = "Master data search unavailable"
MSG_SELECT_UNAVAILABLE = "Gemini selection unavailable"
MSG_SELECT_ERROR = "Failed to select master match"
MSG_SELECT_RATE_LIMITED = "Gemini rate limit hit"
MSG_PIPELINE_ERROR = "Match pipeline error"
MSG_TIMED_OUT = "Match timed out"

# Caller fields with these names are not copied onto the result. This service sets them.
_RESERVED_RESULT_KEYS = frozenset(
    {
        "CustomerId",
        "master",
        "MatchFound",
        "MakeModelGenerated",
        "ModelGenerated",
        "SubCategoryGenerated",
        "Message",
        "Error",
    }
)

_TOKEN = re.compile(r"[a-z0-9]+")
_INVOICE = re.compile(r"\b(inv|invoice|charges)\b|\d{6,}", re.IGNORECASE)
_MIN_TOKEN_LEN = 4
_MIN_SNAP_LEN = 8


def _score(row: dict[str, Any]) -> float | None:
    try:
        return float(row.get("score"))
    except (TypeError, ValueError):
        return None


def _best_score(rows: list[dict[str, Any]]) -> float | None:
    scores = [score for row in rows if (score := _score(row)) is not None]
    return max(scores) if scores else None


def _tokens(text: Any) -> list[str]:
    return [
        token
        for token in _TOKEN.findall(normalize_text(text).casefold())
        if len(token) >= _MIN_TOKEN_LEN
    ]


def _fit(asset_name: str, make_model: Any) -> tuple[int, int]:
    """(matched tokens, negative unmatched) so a closer name sorts first."""
    tokens = _tokens(make_model)
    if not tokens:
        return (0, 0)
    asset = set(_tokens(asset_name))
    matched = sum(1 for token in tokens if token in asset)
    return (matched, -(len(tokens) - matched))


def _shares_long_token(asset_name: str, make_model: Any) -> bool:
    asset = set(_tokens(asset_name))
    return any(token in asset for token in _tokens(make_model))


def _looks_like_invoice(text: str) -> bool:
    return bool(_INVOICE.search(text))


def _merge_candidates(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the higher score when multiple queries return the same row; preserve _primary_score."""
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for group in groups:
        for row in group:
            key = str(row.get("_id") or row.get("modelid") or row.get("makemodelid") or id(row))
            current = merged.get(key)
            if current is None:
                merged[key] = dict(row)
                order.append(key)
                continue
            primary_score = current.get("_primary_score")
            if primary_score is None:
                primary_score = row.get("_primary_score")
            if (_score(row) or 0) > (_score(current) or 0):
                updated = dict(row)
                if primary_score is not None:
                    updated["_primary_score"] = primary_score
                merged[key] = updated
            elif primary_score is not None and current.get("_primary_score") is None:
                current["_primary_score"] = primary_score
    rows = [merged[key] for key in order]
    rows.sort(key=lambda row: _score(row) or 0, reverse=True)
    return rows[: max(PINECONE_TOP_K, 8)]


def _row_match_text(row: dict[str, Any]) -> str:
    """Make plus model, used only to rank candidates. Response fields stay separate."""
    make_model = safe_str(row.get("makemodel")) or ""
    model = safe_str(row.get("model")) or ""
    if make_model and model and model.casefold() not in make_model.casefold():
        return f"{make_model} {model}"
    return make_model or model


def _snap_to_existing(proposed: str, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Use the master whose MakeModel or Model is already inside the rewritten text."""
    proposed_norm = normalize_text(proposed).casefold()
    best: dict[str, Any] | None = None
    best_len = 0
    for row in candidates:
        make_model = _row_match_text(row)
        norm = normalize_text(make_model).casefold()
        if len(norm) < _MIN_SNAP_LEN or norm not in proposed_norm:
            continue
        if len(norm) > best_len:
            best = row
            best_len = len(norm)
    return best


# Every row carrying one of these means the upstream call failed, not the input.
_UPSTREAM_MESSAGES = frozenset(
    {
        MSG_EMBED_FAILED,
        MSG_EMBED_UNAVAILABLE,
        MSG_EMBED_ERROR,
        MSG_PINECONE_UNAVAILABLE,
        MSG_SELECT_UNAVAILABLE,
        MSG_SELECT_ERROR,
        MSG_SELECT_RATE_LIMITED,
        MSG_PIPELINE_ERROR,
        MSG_TIMED_OUT,
    }
)


def _log_stage_failure(item_id: str, stage: str, exc: BaseException) -> None:
    """Log stage failures so they show in ``func start`` (incl. worker threads)."""
    logging.exception("[%s] %s failed: %s", item_id, stage, exc)
    # Azure Functions often drops worker-thread logging; stderr reaches the host console.
    print(
        f"[{item_id}] {stage} failed: {type(exc).__name__}: {exc}",
        file=sys.stderr,
        flush=True,
    )


def _is_unavailable_exc(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(
        token in text
        for token in (
            "503",
            "unavailable",
            "high demand",
            "overloaded",
            "service unavailable",
        )
    )


def _is_rate_limit_exc(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(
        token in text
        for token in (
            "429",
            "resource_exhausted",
            "rate limit",
            "rate_limit",
            "quota",
        )
    )


def _message_for_embed_exc(exc: BaseException) -> str:
    if _is_unavailable_exc(exc):
        return MSG_EMBED_UNAVAILABLE
    return MSG_EMBED_ERROR


def _message_for_select_exc(exc: BaseException) -> str:
    if _is_rate_limit_exc(exc):
        return MSG_SELECT_RATE_LIMITED
    if _is_unavailable_exc(exc):
        return MSG_SELECT_UNAVAILABLE
    return MSG_SELECT_ERROR


def _json_response(body: dict[str, Any], status: int = 200) -> func.HttpResponse:
    import json

    return func.HttpResponse(
        json.dumps(body, ensure_ascii=False),
        status_code=status,
        mimetype="application/json",
    )


def _compact_key(key: Any) -> str:
    return re.sub(r"[\s_]+", "", str(key)).casefold()


def _extract_passthrough_id(
    asset: dict[str, Any],
    primary_key: str,
    compact_aliases: frozenset[str],
) -> Any:
    """Return caller ID value untouched (no coercion/logic), or None when absent."""
    if primary_key in asset:
        return asset[primary_key]
    for key, value in asset.items():
        if _compact_key(key) in compact_aliases:
            return value
    return None


def _echo_input(asset: dict[str, Any], customer_id: int) -> dict[str, Any]:
    echoed: dict[str, Any] = {
        "CustomerId": customer_id,
        "AssetId": _extract_passthrough_id(asset, "AssetId", _ASSET_ID_COMPACT_ALIASES),
        "StagingId": _extract_passthrough_id(asset, "StagingId", _STAGING_ID_COMPACT_ALIASES),
    }
    for key in INPUT_ECHO_KEYS:
        if key in asset:
            echoed[key] = asset[key]
    # Preserve any extra caller fields without inventing names or duplicating ID aliases.
    for key, value in asset.items():
        if (
            key not in echoed
            and key not in _RESERVED_RESULT_KEYS
            and _compact_key(key) not in _ALL_PASSTHROUGH_ID_ALIASES
        ):
            echoed[key] = value
    return echoed


def _master_from_candidate(
    candidate: dict[str, Any],
    *,
    make_model: str,
    make_model_generated: str,
    generated_model: str | None = None,
    replace_model: bool = False,
) -> dict[str, Any]:
    generated = make_model_generated.upper() == "Y"
    make_model_id = None if generated else to_int_or_none(candidate.get("makemodelid"))
    if replace_model:
        model_val = generated_model
        model_id = None
    else:
        model_val = safe_str(candidate.get("model"))
        model_id = to_int_or_none(candidate.get("modelid"))
    return {
        "AssetClass": safe_str(candidate.get("assetclass")),
        "AssetClassId": to_int_or_none(candidate.get("assetclassid")),
        "Category": safe_str(candidate.get("category") or candidate.get("categoryname")),
        "CategoryId": to_int_or_none(candidate.get("categoryid")),
        "SubCategory": safe_str(candidate.get("subcategory")),
        "SubCategoryId": to_int_or_none(candidate.get("subcategoryid")),
        "MakeModel": make_model,
        "MakeModelId": make_model_id,
        "Model": model_val,
        "ModelId": model_id,
    }


def _no_match_result(echoed: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        **echoed,
        "master": None,
        "MatchFound": "N",
        "MakeModelGenerated": "N",
        "ModelGenerated": "N",
        "SubCategoryGenerated": "N",
        "Message": message,
    }


def _raw_asset_class_id(asset: dict[str, Any]) -> Any:
    """Return the caller AssetClassId value, including compact key aliases."""
    if "AssetClassId" in asset:
        return asset.get("AssetClassId")
    for key, value in asset.items():
        if _compact_key(key) == "assetclassid":
            return value
    return None


def _require_asset_class_id(asset: dict[str, Any]) -> tuple[int | None, str | None]:
    """AssetClassId is mandatory. Returns (id, error_message)."""
    if "AssetClassId" not in asset and not any(
        _compact_key(key) == "assetclassid" for key in asset
    ):
        return None, MSG_ASSET_CLASS_ID_REQUIRED
    raw = _raw_asset_class_id(asset)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, MSG_ASSET_CLASS_ID_REQUIRED
    parsed = to_int_or_none(raw)
    if parsed is None:
        return None, MSG_ASSET_CLASS_ID_INVALID
    return parsed, None


def _require_category_for_subcategory(asset: dict[str, Any]) -> str | None:
    """SubCategory text alone is ambiguous when several categories share that name.

    A SubCategory label needs Category or CategoryId. SubCategoryId alone is allowed
    because the ID already identifies the row.
    """
    if _usable_caller_label(_asset_field(asset, "SubCategory")) is None:
        return None
    if to_int_or_none(_asset_field(asset, "SubCategoryId")) is not None:
        return None
    if _usable_caller_label(_asset_field(asset, "Category")) is not None:
        return None
    if to_int_or_none(_asset_field(asset, "CategoryId")) is not None:
        return None
    return MSG_CATEGORY_REQUIRED_WITH_SUBCATEGORY


def _flag_token(raw: Any) -> str | None:
    """Canonical Y or N, or None when the value is blank or not a flag."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    token = str(raw).strip().upper()
    if token in {"Y", "YES", "TRUE", "1"}:
        return "Y"
    if token in {"N", "NO", "FALSE", "0"}:
        return "N"
    return ""


def _raw_named_field(source: dict[str, Any], compact_name: str) -> Any:
    for key, value in source.items():
        if _compact_key(key) == compact_name:
            return value
    return None


def _parse_generation_config(asset: dict[str, Any]) -> tuple[str | None, str | None]:
    """Return (Y|N, error_message).

    ``NewMasterCreationAllowed`` is the batch flag. ``GenerationConfig`` remains
    the per-asset name. A present asset flag wins over the batch flag. Missing
    or blank stays ``Y``. ``N`` searches master and does not generate.
    """
    new_raw = _raw_named_field(asset, "newmastercreationallowed")
    new_flag = _flag_token(new_raw)
    if new_flag == "":
        return None, MSG_NEW_MASTER_FLAG_INVALID
    if new_flag is not None:
        return new_flag, None
    old_flag = _flag_token(_raw_named_field(asset, "generationconfig"))
    if old_flag == "":
        return None, MSG_GENERATION_CONFIG_INVALID
    if old_flag is not None:
        return old_flag, None
    return "Y", None


def _asset_has_creation_flag(asset: dict[str, Any]) -> bool:
    return (
        _flag_token(_raw_named_field(asset, "newmastercreationallowed")) is not None
        or _flag_token(_raw_named_field(asset, "generationconfig")) is not None
    )


def _apply_group_creation_flag(
    asset: dict[str, Any],
    group: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """Copy the batch flag onto an asset that did not set its own.

    Returns (asset, error_message). An invalid batch flag fails the request.
    """
    raw = _raw_named_field(group, "newmastercreationallowed")
    if raw is None or (isinstance(raw, str) and not str(raw).strip()):
        return asset, None
    if _flag_token(raw) == "":
        return asset, MSG_NEW_MASTER_FLAG_INVALID
    if _asset_has_creation_flag(asset):
        return asset, None
    stamped = dict(asset)
    stamped["NewMasterCreationAllowed"] = raw
    return stamped, None


def _asset_field(asset: dict[str, Any], primary: str, *aliases: str) -> Any:
    """Read a caller field by its canonical name, then compact aliases."""
    if primary in asset:
        return asset[primary]
    wanted = frozenset(_compact_key(name) for name in (primary, *aliases))
    for key, value in asset.items():
        if _compact_key(key) in wanted:
            return value
    return None


def _usable_caller_label(value: Any) -> str | None:
    """Non-blank caller text. Placeholders such as NA do not count as filled."""
    text = safe_str(value)
    if not text or _is_placeholder_make_model(text):
        return None
    return text


def _caller_supplied_master(asset: dict[str, Any]) -> dict[str, Any] | None:
    """Master built only from caller fields, when class, category, subcategory, and make are filled.

    Model is included when the caller sent one. A missing piece returns None so the
    row still goes through search.
    """
    asset_class = _usable_caller_label(_asset_field(asset, "AssetClass"))
    asset_class_id = to_int_or_none(_asset_field(asset, "AssetClassId"))
    category = _usable_caller_label(_asset_field(asset, "Category"))
    category_id = to_int_or_none(_asset_field(asset, "CategoryId"))
    sub_category = _usable_caller_label(_asset_field(asset, "SubCategory"))
    sub_category_id = to_int_or_none(_asset_field(asset, "SubCategoryId"))
    make_model = _usable_caller_label(
        _asset_field(asset, "MakeModel")
    ) or _usable_caller_label(_asset_field(asset, "Make"))
    if (
        asset_class is None
        or asset_class_id is None
        or category is None
        or category_id is None
        or sub_category is None
        or sub_category_id is None
        or make_model is None
    ):
        return None
    model = _usable_caller_label(_asset_field(asset, "Model"))
    generation_config, _ = _parse_generation_config(asset)
    if model is None and generation_config != "N":
        return None
    return {
        "AssetClass": asset_class,
        "AssetClassId": asset_class_id,
        "Category": category,
        "CategoryId": category_id,
        "SubCategory": sub_category,
        "SubCategoryId": sub_category_id,
        "MakeModel": make_model,
        "MakeModelId": to_int_or_none(_asset_field(asset, "MakeModelId")),
        "Model": model,
        "ModelId": to_int_or_none(_asset_field(asset, "ModelId")) if model else None,
    }


def _caller_supplied_result(
    echoed: dict[str, Any],
    master: dict[str, Any],
) -> dict[str, Any]:
    """Caller already filled the master. Same catalog-hit shape, nothing generated."""
    return {
        **echoed,
        "master": master,
        "MatchFound": "Y",
        "MakeModelGenerated": "N",
        "ModelGenerated": "N",
        "SubCategoryGenerated": "N",
        "Message": None,
    }


def _generation_blocked_result(echoed: dict[str, Any]) -> dict[str, Any]:
    """GenerationConfig=N and nothing usable in master.

    Same result JSON shape as always: echo caller fields, ``master: null``, flags ``N``,
    ``Message: null`` (no wipe/generation payload).
    """
    return {
        **echoed,
        "master": None,
        "MatchFound": "N",
        "MakeModelGenerated": "N",
        "ModelGenerated": "N",
        "SubCategoryGenerated": "N",
        "Message": None,
    }


_HierarchyLink = tuple[int | None, str | None, int | None, str | None]
_WIPE_HIERARCHY_CACHE_TTL_SEC = 300.0
_wipe_hierarchy_cache: dict[tuple[Any, ...], tuple[float, list[dict[str, Any]]]] = {}
_wipe_hierarchy_cache_lock = threading.Lock()


def _extract_hierarchy_links(
    scoped_candidates: list[dict[str, Any]] | None,
    *,
    preferred_class_text: str | None = None,
) -> list[_HierarchyLink]:
    """Return ordered unique (AssetClassId, AssetClass, CategoryId, Category) links."""
    if not scoped_candidates:
        return []
    pref = (preferred_class_text or "").strip()

    # Deterministic ordering across case variants and Pinecone score order:
    # canonical (AssetClassId, CategoryId, casefolded labels) first, exact-case tie-break last.
    def _link_sort_key(row: dict[str, Any]) -> tuple[int, int, str, str, int, str, str]:
        ac_id = to_int_or_none(row.get("assetclassid"))
        cat_id = to_int_or_none(row.get("categoryid"))
        ac_name = safe_str(row.get("assetclass")) or ""
        cat_name = safe_str(row.get("category") or row.get("categoryname")) or ""
        return (
            ac_id if ac_id is not None else 10**12,
            cat_id if cat_id is not None else 10**12,
            ac_name.casefold(),
            cat_name.casefold(),
            0 if (pref and ac_name == pref) else 1,
            ac_name,
            cat_name,
        )

    ordered_rows = sorted(scoped_candidates, key=_link_sort_key)
    seen: set[tuple[int | None, str, int | None, str]] = set()
    out: list[_HierarchyLink] = []
    for row in ordered_rows:
        ac_id = to_int_or_none(row.get("assetclassid"))
        ac_name = safe_str(row.get("assetclass"))
        cat_id = to_int_or_none(row.get("categoryid"))
        cat_name = safe_str(row.get("category") or row.get("categoryname"))
        if ac_id is None and not ac_name and cat_id is None and not cat_name:
            continue
        norm_key = (
            ac_id,
            normalize_hierarchy_label(ac_name),
            cat_id,
            normalize_hierarchy_label(cat_name),
        )
        if norm_key in seen:
            continue
        seen.add(norm_key)
        out.append((ac_id, ac_name, cat_id, cat_name))
    return out


def _resolve_wipe_hierarchy(
    echoed: dict[str, Any],
    scoped_candidates: list[dict[str, Any]] | None,
    *,
    parent_class_candidates: list[dict[str, Any]] | None = None,
) -> tuple[str | None, int | None, str | None, int | None, list[_HierarchyLink]]:
    """Resolve (AssetClass, AssetClassId, Category, CategoryId, multi_mapped_links).

    Strictly honors caller-supplied AssetClass/Category; never borrows taxonomy from
    unrelated candidates when caller omitted hierarchy constraints.
    """
    caller_class = safe_str(echoed.get("AssetClass"))
    caller_class_id = to_int_or_none(echoed.get("AssetClassId"))
    caller_cat = safe_str(echoed.get("Category"))
    caller_cat_id = to_int_or_none(echoed.get("CategoryId"))

    caller_gave_class = bool(caller_class or caller_class_id is not None)
    caller_gave_cat = bool(caller_cat or caller_cat_id is not None)
    if not (caller_gave_class or caller_gave_cat):
        return caller_class, caller_class_id, caller_cat, caller_cat_id, []

    links = _extract_hierarchy_links(scoped_candidates, preferred_class_text=caller_class)
    cat_links = [lnk for lnk in links if lnk[2] is not None or lnk[3]]

    resolved_class = caller_class
    resolved_class_id = caller_class_id
    resolved_cat = caller_cat
    resolved_cat_id = caller_cat_id

    if caller_gave_class:
        class_source = links or _extract_hierarchy_links(
            parent_class_candidates, preferred_class_text=caller_class
        )
        unique_class_ids = {lnk[0] for lnk in class_source if lnk[0] is not None}
        unique_class_names = {lnk[1] for lnk in class_source if lnk[1]}
        if resolved_class_id is None and len(unique_class_ids) == 1:
            resolved_class_id = next(iter(unique_class_ids))
        if resolved_class is None and len(unique_class_names) == 1:
            resolved_class = next(iter(unique_class_names))

    if caller_gave_cat:
        # Caller explicitly provided Category (and optionally AssetClass):
        # bind CategoryId ONLY when mapped within this exact hierarchy scope.
        unique_cat_ids = {lnk[2] for lnk in cat_links if lnk[2] is not None}
        unique_cat_names = {lnk[3] for lnk in cat_links if lnk[3]}
        if resolved_cat_id is None and len(unique_cat_ids) == 1:
            resolved_cat_id = next(iter(unique_cat_ids))
        if resolved_cat is None and len(unique_cat_names) == 1:
            resolved_cat = next(iter(unique_cat_names))
        if caller_gave_class and resolved_class_id is None and len(cat_links) == 1:
            resolved_class_id = cat_links[0][0]
        return resolved_class, resolved_class_id, resolved_cat, resolved_cat_id, []

    # Caller gave AssetClass only (no Category): restrict strictly to categories mapped
    # under that AssetClass in master data.
    # Deduplicate by (CategoryId, normalized Category) while keeping parent AssetClass link atomic.
    unique_mapped: list[_HierarchyLink] = []
    seen_cats: set[tuple[int | None, str]] = set()
    for lnk in cat_links:
        ckey = (lnk[2], normalize_hierarchy_label(lnk[3]))
        if ckey in seen_cats:
            continue
        seen_cats.add(ckey)
        unique_mapped.append(lnk)

    if len(unique_mapped) == 1:
        ac_id, ac_name, cat_id, cat_name = unique_mapped[0]
        if resolved_class_id is None and ac_id is not None:
            resolved_class_id = ac_id
        if resolved_class is None and ac_name:
            resolved_class = ac_name
        return resolved_class, resolved_class_id, cat_name, cat_id, []

    if len(unique_mapped) > 1:
        return resolved_class, resolved_class_id, None, None, unique_mapped

    return resolved_class, resolved_class_id, resolved_cat, resolved_cat_id, []


def _discover_scoped_hierarchy_rows(
    probe_embedding: list[float] | None,
    *,
    customer_id: int,
    asset_class_id: int | None = None,
    asset_class: str | None = None,
    category_id: int | None = None,
    category: str | None = None,
    request_id: str = "",
) -> list[dict[str, Any]]:
    """Fetch full set of hierarchy-scoped rows (up to 500) so multi-category AssetClasses are complete."""
    if not probe_embedding:
        return []
    cache_key = (
        id(query_masterdata),
        customer_id,
        asset_class_id,
        normalize_hierarchy_label(asset_class),
        category_id,
        normalize_hierarchy_label(category),
    )
    now = time.monotonic()
    with _wipe_hierarchy_cache_lock:
        cached = _wipe_hierarchy_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < _WIPE_HIERARCHY_CACHE_TTL_SEC:
            return cached[1]

    rows = _scoped_query_masterdata(
        probe_embedding,
        customer_id=customer_id,
        asset_class_id=asset_class_id,
        asset_class=asset_class,
        category_id=category_id,
        category=category,
        top_k=500,
        request_id=request_id,
    )
    # Keep only unique taxonomy links in cache (compact memory footprint).
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for r in rows:
        sig = (
            to_int_or_none(r.get("assetclassid")),
            safe_str(r.get("assetclass")),
            to_int_or_none(r.get("categoryid")),
            safe_str(r.get("category") or r.get("categoryname")),
            to_int_or_none(r.get("subcategoryid")),
            normalize_hierarchy_label(r.get("subcategory")),
        )
        if sig in seen:
            continue
        seen.add(sig)
        deduped.append(r)

    with _wipe_hierarchy_cache_lock:
        _wipe_hierarchy_cache[cache_key] = (now, deduped)
    return deduped


def _search_exact_catalog_make(
    probe_embedding: list[float],
    *,
    echoed: dict[str, Any],
    asset_name: str,
    request_id: str,
) -> dict[str, Any] | None:
    """Look through the caller's class and category for a MakeModel that is the asset name.

    The first search only keeps a handful of nearest rows. A short name such as DELL can
    sit further down that list, so this pass reads a wider slice of the same scope.
    """
    customer_id = to_int_or_none(echoed.get("CustomerId"))
    if customer_id is None:
        return None
    sub_category_id = to_int_or_none(echoed.get("SubCategoryId"))
    sub_category = safe_str(echoed.get("SubCategory"))
    try:
        rows = _scoped_query_masterdata(
            probe_embedding,
            customer_id=customer_id,
            asset_class_id=to_int_or_none(echoed.get("AssetClassId")),
            asset_class=safe_str(echoed.get("AssetClass")),
            category_id=to_int_or_none(echoed.get("CategoryId")),
            category=safe_str(echoed.get("Category")),
            sub_category_id=sub_category_id,
            sub_category=sub_category,
            top_k=500,
            request_id=request_id,
        )
    except Exception as exc:
        _log_stage_failure(request_id, "exact-make", exc)
        return None
    return _pick_exact_catalog_make(
        rows,
        asset_name,
        sub_category_id=sub_category_id,
        sub_category=sub_category,
        caller_model=safe_str(echoed.get("Model")),
    )


def _caller_locked_subcategory(
    echoed: dict[str, Any],
    offered: list[tuple[str, int | None]] | None = None,
) -> tuple[str | None, int | None] | None:
    """Subcategory the caller already filled. None when both the label and the id are blank.

    A new master keeps this pair. The model does not replace it, and a saved suggestion
    does not replace it. A label that is exactly one offered catalog label uses that
    stored spelling and id when the caller did not send a different id.
    """
    label = _usable_caller_label(echoed.get("SubCategory"))
    sub_id = to_int_or_none(echoed.get("SubCategoryId"))
    if label is None and sub_id is None:
        return None
    catalog = list(offered or [])
    if label is not None:
        named = _subcategory_named_by_model(label, catalog)
        if named is not None and (sub_id is None or named[1] == sub_id):
            stored_label, stored_id = named
            return stored_label, sub_id if sub_id is not None else stored_id
    if label is None:
        for stored_label, stored_id in catalog:
            if stored_id == sub_id and stored_label:
                return stored_label, sub_id
    return label, sub_id


def _generated_without_master(
    echoed: dict[str, Any],
    asset_name: str,
    asset_description: str,
    request_id: str,
    message: str,
    deadline: float | None,
    *,
    scoped_candidates: list[dict[str, Any]] | None = None,
    probe_embedding: list[float] | None = None,
    allow_generation: bool = True,
    debug: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """No master row fit. Generate MakeModel and Model under the caller hierarchy.

    Class and category stay with the caller. A subcategory they already sent stays too,
    with its id, and is not treated as generated.
    """
    # An exact stored make is a catalog hit even when review said none of the nearest rows fit.
    sub_category_id = to_int_or_none(echoed.get("SubCategoryId"))
    sub_category = safe_str(echoed.get("SubCategory"))
    exact = _pick_exact_catalog_make(
        list(scoped_candidates or []),
        asset_name,
        sub_category_id=sub_category_id,
        sub_category=sub_category,
        caller_model=safe_str(echoed.get("Model")),
    )
    if (
        exact is None
        and probe_embedding
        and not _deadline_hit(deadline)
    ):
        exact = _search_exact_catalog_make(
            probe_embedding,
            echoed=echoed,
            asset_name=asset_name,
            request_id=request_id,
        )
    if exact is not None:
        if debug is not None:
            debug["decision_path"] = "exact_make"
        return _exact_catalog_match_result(echoed, exact)
    if not allow_generation:
        return _generation_blocked_result(echoed)
    if _deadline_hit(deadline):
        return _error_result(echoed, MSG_TIMED_OUT)

    caller_class = safe_str(echoed.get("AssetClass"))
    caller_class_id = to_int_or_none(echoed.get("AssetClassId"))
    caller_cat = safe_str(echoed.get("Category"))
    caller_cat_id = to_int_or_none(echoed.get("CategoryId"))
    customer_id = to_int_or_none(echoed.get("CustomerId"))

    combined_scoped = list(scoped_candidates or [])
    parent_class_rows: list[dict[str, Any]] = []
    if (
        probe_embedding
        and customer_id is not None
        and (caller_class or caller_class_id is not None or caller_cat or caller_cat_id is not None)
        and not _deadline_hit(deadline)
    ):
        try:
            discovered = _discover_scoped_hierarchy_rows(
                probe_embedding,
                customer_id=customer_id,
                asset_class_id=caller_class_id,
                asset_class=caller_class,
                category_id=caller_cat_id,
                category=caller_cat,
                request_id=request_id,
            )
            combined_scoped.extend(discovered)
            if (
                not combined_scoped
                and (caller_class or caller_class_id is not None)
                and (caller_cat or caller_cat_id is not None)
            ):
                # Caller gave existing AssetClass + brand-new Category: still resolve AssetClassId.
                parent_class_rows = _discover_scoped_hierarchy_rows(
                    probe_embedding,
                    customer_id=customer_id,
                    asset_class_id=caller_class_id,
                    asset_class=caller_class,
                    request_id=request_id,
                )
        except Exception as exc:
            _log_stage_failure(request_id, "hierarchy-discover", exc)

    (
        resolved_class,
        resolved_class_id,
        resolved_cat,
        resolved_cat_id,
        multi_mapped_links,
    ) = _resolve_wipe_hierarchy(
        echoed,
        combined_scoped,
        parent_class_candidates=parent_class_rows or None,
    )

    prompt_context = dict(echoed)
    if resolved_class:
        prompt_context["AssetClass"] = resolved_class
    if resolved_cat:
        prompt_context["Category"] = resolved_cat

    mapped_cat_pairs = (
        [(lnk[2], lnk[3] or "") for lnk in multi_mapped_links] if multi_mapped_links else None
    )

    offer_category_id = resolved_cat_id if resolved_cat_id is not None else caller_cat_id
    offer_category = resolved_cat or caller_cat
    offered = _offered_subcategories(
        combined_scoped,
        asset_name,
        asset_description,
        category_id=offer_category_id,
        category=offer_category,
    )

    def _produce_suggestion() -> PendingSuggestion:
        nonlocal resolved_class, resolved_class_id, resolved_cat, resolved_cat_id
        wipe_data: dict[str, Any] = {}
        try:
            wipe_data = _generate_wipe_master_details(
                asset_name,
                asset_description,
                prompt_context,
                request_id,
                mapped_categories=mapped_cat_pairs,
                existing_subcategories=[
                    label for label, _sub_id in offered[:_MAX_OFFERED_SUBCATEGORIES]
                ],
            )
        except Exception as exc:
            _log_stage_failure(request_id, "select", exc)

        scoped_for_sub = combined_scoped
        offered_for_cat = offered
        if multi_mapped_links and resolved_cat is None and resolved_cat_id is None:
            picked_idx = to_int_or_none(wipe_data.get("mapped_category_index"))
            if picked_idx is None or picked_idx < 1 or picked_idx > len(multi_mapped_links):
                picked_idx = 1
            picked_ac_id, picked_ac_name, picked_cat_id, picked_cat_name = multi_mapped_links[
                picked_idx - 1
            ]
            if resolved_class_id is None and picked_ac_id is not None:
                resolved_class_id = picked_ac_id
            if resolved_class is None and picked_ac_name:
                resolved_class = picked_ac_name
            resolved_cat_id = picked_cat_id
            resolved_cat = picked_cat_name or None
            if (
                probe_embedding
                and customer_id is not None
                and (resolved_cat_id is not None or resolved_cat)
                and not _deadline_hit(deadline)
            ):
                try:
                    cat_rows = _discover_scoped_hierarchy_rows(
                        probe_embedding,
                        customer_id=customer_id,
                        asset_class_id=resolved_class_id if resolved_class_id is not None else caller_class_id,
                        asset_class=resolved_class or caller_class,
                        category_id=resolved_cat_id,
                        category=resolved_cat,
                        request_id=request_id,
                    )
                    if cat_rows:
                        scoped_for_sub = list(combined_scoped) + list(cat_rows)
                except Exception as exc:
                    _log_stage_failure(request_id, "hierarchy-discover-cat", exc)
            offered_for_cat = _offered_subcategories(
                scoped_for_sub,
                asset_name,
                asset_description,
                category_id=resolved_cat_id,
                category=resolved_cat,
            )

        produced_make, produced_model, produced_model_flag = _normalize_generated_make_and_model(
            wipe_data.get("make_model"),
            wipe_data.get("model"),
            asset_name,
        )
        named = _subcategory_named_by_model(wipe_data.get("sub_category"), offered_for_cat)
        if named is not None:
            produced_sub, produced_sub_id = named
            produced_sub_flag = "N"
        else:
            produced_sub, produced_sub_id = _best_existing_subcategory(
                scoped_for_sub,
                asset_name,
                asset_description,
                category_id=resolved_cat_id if resolved_cat_id is not None else offer_category_id,
                category=resolved_cat or offer_category,
            )
            produced_sub_flag = "N"
        if (
            produced_sub is None
            and ENABLE_SUBCATEGORY_GENERATION
            and not _deadline_hit(deadline)
        ):
            produced_sub = sanitize_prompt_field(
                wipe_data.get("sub_category"),
                MAX_PROMPT_FIELD_LENGTH,
            )
            if produced_sub:
                produced_sub_flag = "Y"
            else:
                produced_sub = None
                produced_sub_id = None
        locked = _caller_locked_subcategory(echoed, offered_for_cat)
        if locked is not None:
            produced_sub, produced_sub_id = locked
            produced_sub_flag = "N"
        return PendingSuggestion(
            make_model=produced_make,
            model=produced_model,
            model_generated=produced_model_flag,
            sub_category=produced_sub,
            sub_generated=produced_sub_flag,
            category=resolved_cat,
            category_id=resolved_cat_id,
            sub_category_id=produced_sub_id if produced_sub_flag == "N" else None,
        )

    # Same customer + class + category + product reuses the first wording,
    # including the other rows in this batch of 50.
    suggestion_key = make_suggestion_key(
        customer_id=customer_id,
        asset_class_id=resolved_class_id if resolved_class_id is not None else caller_class_id,
        category_id=resolved_cat_id if resolved_cat_id is not None else caller_cat_id,
        category=resolved_cat or caller_cat,
        asset_name=asset_name,
    )
    if suggestion_key is None:
        saved = _produce_suggestion()
    else:
        saved = get_pending_store().get_or_create(suggestion_key, _produce_suggestion)
    if resolved_cat is None and saved.category:
        resolved_cat = saved.category
        resolved_cat_id = saved.category_id
    proposed_make = saved.make_model
    proposed_model = saved.model
    model_generated = saved.model_generated
    locked = _caller_locked_subcategory(echoed, offered)
    if locked is not None:
        sub_category, sub_category_id = locked
        sub_generated = "N"
    else:
        sub_category = saved.sub_category
        sub_generated = saved.sub_generated
        sub_category_id = saved.sub_category_id if sub_generated == "N" else None
        if resolved_cat is None and resolved_cat_id is None:
            # No Category resolved: never return a SubCategory without its Category.
            sub_category = None
            sub_generated = "N"
            sub_category_id = None

    audit_indicator, tracking_method, audit_method = resolve_asset_tracking(
        {},
        asset_name=asset_name,
        asset_description=asset_description,
        asset_class=resolved_class or caller_class,
        category=resolved_cat or caller_cat,
        uom=extract_uom_from_asset(echoed),
    )
    split_flag = resolve_split_flag(
        None,
        uom=extract_uom_from_asset(echoed),
    )

    return {
        **echoed,
        "master": {
            "AssetClass": resolved_class,
            "AssetClassId": resolved_class_id,
            "Category": resolved_cat,
            "CategoryId": resolved_cat_id,
            "SubCategory": sub_category,
            "SubCategoryId": sub_category_id,
            "MakeModel": proposed_make,
            "MakeModelId": None,
            "Model": proposed_model,
            "ModelId": None,
            "AuditIndicator": audit_indicator,
            "TrackingMethod": tracking_method,
            "AuditMethod": audit_method,
            "Split": split_flag,
        },
        "MatchFound": "N",
        "MakeModelGenerated": "Y",
        "ModelGenerated": model_generated,
        "SubCategoryGenerated": sub_generated,
        "Message": message,
    }


def _error_result(echoed: dict[str, Any], message: str) -> dict[str, Any]:
    return {
        **echoed,
        "master": None,
        "MatchFound": "N",
        "MakeModelGenerated": "N",
        "ModelGenerated": "N",
        "SubCategoryGenerated": "N",
        "Message": message,
        "Error": True,
    }


def _apply_llm_choice(
    asset_name: str,
    candidates: list[dict[str, Any]],
    llm: dict[str, Any],
) -> tuple[dict[str, Any] | None, str, str | None]:
    """Return (master, make_model_generated, message).

    ``message`` is a fixed status string from this service (never LLM prose).
    Classification always comes from the chosen candidate.
    ``master`` is None when the model reports that nothing fits.
    """
    index = to_int_or_none(llm.get("candidate_index"))
    if index == 0:
        return None, "N", MSG_NO_ACCEPTABLE_MATCH
    if index is None or index < 1 or index > len(candidates):
        # Fallback: first candidate; keep its MakeModel.
        chosen = candidates[0]
        mm = safe_str(chosen.get("makemodel")) or ""
        return (
            _master_from_candidate(chosen, make_model=mm, make_model_generated="N"),
            "N",
            MSG_FALLBACK_INDEX,
        )

    chosen = candidates[index - 1]
    pinecone_mm = safe_str(chosen.get("makemodel")) or ""
    proposed = safe_str(llm.get("make_model")) or pinecone_mm
    flag_raw = str(llm.get("make_model_generated") or "N").strip().upper()
    generated = flag_raw == "Y"

    # Enforce: if text equals Pinecone MakeModel, never mark generated / never null the id.
    if texts_match(proposed, pinecone_mm):
        proposed = pinecone_mm
        generated = False
    # If model claimed N but changed text, treat as generated.
    if not generated and not texts_match(proposed, pinecone_mm):
        generated = True
    # Empty proposed → keep Pinecone value.
    if not proposed:
        proposed = pinecone_mm
        generated = False

    # Generated MakeModel is untrusted — sanitize length/control chars.
    if generated:
        cleaned = sanitize_make_model(proposed, MAX_MAKE_MODEL_LENGTH)
        if not cleaned:
            proposed = pinecone_mm
            generated = False
        else:
            proposed = cleaned
            if texts_match(proposed, pinecone_mm):
                proposed = pinecone_mm
                generated = False

    # "LINEAR WORKSTATION - 1200x650" still is the existing LINEAR WORKSTATION row.
    if generated:
        snapped = _snap_to_existing(proposed, candidates)
        if snapped is not None:
            chosen = snapped
            proposed = safe_str(snapped.get("makemodel")) or proposed
            pinecone_mm = proposed
            generated = False

    # Prefer the candidate whose MakeModel or Model shares the asset's tokens.
    best = max(candidates, key=lambda row: _fit(asset_name, _row_match_text(row)))
    best_fit = _fit(asset_name, _row_match_text(best))
    chosen_fit = _fit(asset_name, _row_match_text(chosen))
    if best_fit[0] >= 2 and best_fit > chosen_fit:
        chosen = best
        proposed = safe_str(chosen.get("makemodel")) or ""
        pinecone_mm = proposed
        generated = False

    # A related master already exists. Do not mint a new MakeModel from the asset text.
    if generated and _shares_long_token(asset_name, _row_match_text(chosen) or pinecone_mm):
        proposed = pinecone_mm
        generated = False

    flag = "Y" if generated else "N"
    master = _master_from_candidate(
        chosen,
        make_model=proposed,
        make_model_generated=flag,
    )
    logging.debug(
        "LLM pick asset=%r index=%s generated=%s pinecone_mm=%r final_mm=%r",
        asset_name,
        index,
        flag,
        pinecone_mm,
        proposed,
    )
    return master, flag, None


_PLACEHOLDER_MAKE_MODELS = frozenset(
    {"", "na", "none", "null", "nil", "notavailable", "notapplicable"}
)


def _is_placeholder_make_model(value: Any) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", normalize_text(value).casefold())
    return compact in _PLACEHOLDER_MAKE_MODELS


def _row_respects_caller_subcategory(
    row: dict[str, Any],
    *,
    sub_category_id: int | None,
    sub_category: str | None,
) -> bool:
    """A caller subcategory lock keeps an exact make in a different subcategory from winning."""
    if sub_category_id is not None:
        return to_int_or_none(row.get("subcategoryid")) == sub_category_id
    if sub_category:
        label = safe_str(row.get("subcategory"))
        return bool(label) and hierarchy_labels_match(label, sub_category)
    return True


def _candidate_exact_make_and_model_match(
    row: dict[str, Any],
    asset_name: str,
    *,
    caller_model: str | None = None,
) -> bool:
    """True when catalog MakeModel + Model match AssetName (compact) or AssetName + caller Model."""
    mm = safe_str(row.get("makemodel"))
    md = safe_str(row.get("model"))
    if not mm or not md or _is_placeholder_make_model(mm) or _is_placeholder_make_model(md):
        return False
    mm_tokens = _model_tokens(mm)
    md_tokens = _model_tokens(md)
    if not mm_tokens or not md_tokens:
        return False
    compact_mm = "".join(mm_tokens)
    compact_md = "".join(md_tokens)
    compact_name = "".join(_model_tokens(asset_name))
    if compact_name and compact_name == compact_mm + compact_md:
        return True
    if caller_model:
        compact_caller_md = "".join(_model_tokens(caller_model))
        name_tokens = set(_model_tokens(asset_name))
        if (
            compact_caller_md
            and compact_caller_md == compact_md
            and all(tok in name_tokens for tok in mm_tokens)
        ):
            return True
    return False


def _canonical_hierarchy_label(
    rows: list[dict[str, Any]],
    id_key: str,
    label_key: str,
    wanted_id: int | None,
    fallback: str | None,
) -> str | None:
    """Master's most common spelling for ``wanted_id``, only when the caller sent a label.

    An ID-only caller keeps the old behavior (no hierarchy text is added).
    """
    if wanted_id is None or not safe_str(fallback):
        return fallback
    counts: dict[str, int] = {}
    for row in rows:
        if to_int_or_none(row.get(id_key)) != wanted_id:
            continue
        label = safe_str(row.get(label_key))
        if label:
            counts[label] = counts.get(label, 0) + 1
    if not counts:
        return fallback
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def _pick_exact_catalog_make(
    rows: list[dict[str, Any]],
    asset_name: str,
    *,
    sub_category_id: int | None = None,
    sub_category: str | None = None,
    caller_model: str | None = None,
) -> dict[str, Any] | None:
    """Catalog row whose MakeModel (or MakeModel+Model) matches the caller's input.

    Several exact rows: highest score, then lowest MakeModelId. A different subcategory
    than the one the caller sent is not a match.
    """
    in_scope = [
        row
        for row in rows
        if _row_respects_caller_subcategory(
            row,
            sub_category_id=sub_category_id,
            sub_category=sub_category,
        )
    ]
    exact_both = [
        row
        for row in in_scope
        if _candidate_exact_make_and_model_match(row, asset_name, caller_model=caller_model)
    ]
    if exact_both:
        return _stable_master(exact_both)
    matches = [row for row in in_scope if _candidate_exact_make_model_match(row, asset_name)]
    if not matches:
        return None
    return _stable_master(matches)


def _exact_catalog_match_result(echoed: dict[str, Any], chosen: dict[str, Any]) -> dict[str, Any]:
    """Return the stored catalog row. Do not invent a make, model, or subcategory."""
    stored = safe_str(chosen.get("makemodel")) or ""
    return {
        **echoed,
        "master": _master_from_candidate(chosen, make_model=stored, make_model_generated="N"),
        "MatchFound": "Y",
        "MakeModelGenerated": "N",
        "ModelGenerated": "N",
        "SubCategoryGenerated": "N",
        "Message": None,
    }


def _stable_master(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    """Highest Pinecone score, then lowest MakeModelId. Same input, same row."""

    def sort_key(row: dict[str, Any]) -> tuple[float, int, str]:
        score = _score(row)
        mmid = to_int_or_none(row.get("makemodelid"))
        return (
            -(score if score is not None else -1.0),
            mmid if mmid is not None else 10**12,
            str(row.get("_id") or ""),
        )

    return sorted(candidates, key=sort_key)[0]


_MODEL_SERIAL_RE = re.compile(r"\S*\d{6,}\S*")
_MODEL_DIMENSION_RE = re.compile(r"^\d+(?:x\d+)+[a-z]*$")
_MODEL_UNIT_TOKEN_RE = re.compile(
    r"^\d+(?:gb|tb|mb|kva|va|ah|wh|kwh|kw|hp|ton|tr|ft|mm|cm|m|kg|g|hz|v|a|w|ltr|ml|inch|in)$"
)


def _model_tokens(text: Any) -> list[str]:
    return _TOKEN.findall(normalize_text(text).casefold())


def _stored_model_matches_input(
    stored_model: str,
    asset_name: str,
    asset_description: str = "",
    *,
    make_model: str = "",
    sub_category: str = "",
    caller_model: str = "",
) -> bool:
    """True when catalog Model matches AssetName/Description/caller Model without contradiction."""
    m_tokens = _model_tokens(stored_model)
    if not m_tokens:
        return False
    combined_input = f"{asset_name} {asset_description} {caller_model}".strip()
    haystack = set(_model_tokens(combined_input))
    if all(tok in haystack for tok in m_tokens):
        return True
    compact_model = "".join(m_tokens)
    compact_haystack = "".join(_model_tokens(combined_input))
    if len(compact_model) >= 2 and compact_model in compact_haystack:
        return True
    # Allow partial/family model match (e.g. "Dell Latitude" -> "Latitude 5440",
    # "HP M404dn Printer" -> "LaserJet Pro M404dn") when input has no conflicting tokens.
    ignore_tokens = set(_model_tokens(make_model)) | set(_model_tokens(sub_category))
    input_model_tokens = [tok for tok in _model_tokens(f"{asset_name} {caller_model}") if tok not in ignore_tokens]
    m_token_set = set(m_tokens)
    if input_model_tokens and all(tok in m_token_set for tok in input_model_tokens):
        return True
    return False


def _has_distinct_model_code_hint(asset_name: str, existing_make_model: str) -> bool:
    """Detect obvious alphanumeric model codes (e.g. G10, M3, M404dn, T14, C8300) not in MakeModel."""
    cleaned = _MODEL_SERIAL_RE.sub(" ", normalize_text(asset_name))
    make_tokens = set(_model_tokens(existing_make_model))
    for tok in _model_tokens(cleaned):
        if tok in make_tokens:
            continue
        if _MODEL_DIMENSION_RE.match(tok) or _MODEL_UNIT_TOKEN_RE.match(tok):
            continue
        if any(ch.isalpha() for ch in tok) and any(ch.isdigit() for ch in tok):
            return True
    return False


def _normalize_generated_model_only(
    raw_model: Any,
    existing_make_model: str,
) -> tuple[str | None, str]:
    """Sanitize a generated Model against an existing MakeModel; return ``(model, model_generated)``."""
    model_clean = sanitize_make_model(raw_model, MAX_MAKE_MODEL_LENGTH)
    if _is_placeholder_make_model(model_clean):
        return None, "N"

    make_clean = sanitize_make_model(existing_make_model, MAX_MAKE_MODEL_LENGTH)
    if make_clean:
        for sep in (" ", "-"):
            prefix = f"{make_clean}{sep}"
            if model_clean.casefold().startswith(prefix.casefold()):
                model_clean = sanitize_make_model(
                    model_clean[len(prefix) :],
                    MAX_MAKE_MODEL_LENGTH,
                )
                break

    if _is_placeholder_make_model(model_clean) or (
        make_clean and texts_match(model_clean, make_clean)
    ):
        return None, "N"
    return model_clean, "Y"


def _normalize_generated_make_and_model(
    raw_make_model: Any,
    raw_model: Any,
    fallback_asset_name: str,
) -> tuple[str, str | None, str]:
    """Sanitize generated Make + Model split and return ``(make_model, model, model_generated)``."""
    make_model = sanitize_make_model(raw_make_model, MAX_MAKE_MODEL_LENGTH)
    if _is_placeholder_make_model(make_model):
        make_model = sanitize_make_model(fallback_asset_name, MAX_MAKE_MODEL_LENGTH)

    model, model_generated = _normalize_generated_model_only(raw_model, make_model)
    return make_model, model, model_generated


def _generate_make_and_model_details(
    asset_name: str,
    asset_description: str,
    request_id: str,
) -> dict[str, Any]:
    """Generate split Make (make_model) and Model (model) for partial matches."""
    prompt = build_make_and_model_prompt(asset_name, asset_description)
    data = generate_json(prompt, request_id=request_id)
    return data if isinstance(data, dict) else {}


def _generate_model_only_details(
    asset_name: str,
    asset_description: str,
    make_model: str,
    request_id: str,
) -> dict[str, Any]:
    """Generate only Model (model) when MakeModel matched master."""
    prompt = build_model_only_prompt(
        asset_name,
        asset_description,
        make_model=make_model,
    )
    data = generate_json(prompt, request_id=request_id)
    return data if isinstance(data, dict) else {}


_BRAND_STOP_TOKENS = frozenset(
    {
        "in",
        "on",
        "of",
        "to",
        "for",
        "and",
        "the",
        "with",
        "by",
        "at",
        "no",
        "na",
        "nil",
        "null",
        "none",
        "gb",
        "tb",
        "mb",
        "kg",
        "mm",
        "cm",
        "ft",
        "mtr",
        "ltr",
        "kva",
        "kw",
        "ton",
        "nos",
        "pcs",
        "ea",
    }
)
_MIN_MAKEMODEL_RESCUE_SCORE = 0.52
_MIN_EXACT_MAKEMODEL_SCORE = 0.40


def _meaningful_make_or_type_tokens(text: Any) -> list[str]:
    return [
        tok
        for tok in _model_tokens(text)
        if len(tok) >= 2 and not tok.isdigit() and tok not in _BRAND_STOP_TOKENS
    ]


def _candidate_exact_make_model_match(row: dict[str, Any], asset_name: str) -> bool:
    """True when catalog MakeModel is the same product label as AssetName (e.g. Ambulance)."""
    mm = safe_str(row.get("makemodel"))
    name = safe_str(asset_name)
    if not mm or not name or _is_placeholder_make_model(mm):
        return False
    if texts_match(mm, name):
        return True
    return normalize_hierarchy_label(mm) == normalize_hierarchy_label(name)


def _candidate_shares_make_token(
    row: dict[str, Any],
    asset_name: str,
    asset_description: str = "",
) -> bool:
    """True when candidate's MakeModel (incl. 2-3 char brands like HP, LG, IR) appears in input."""
    if _candidate_exact_make_model_match(row, asset_name):
        return True
    mm = safe_str(row.get("makemodel"))
    if _is_placeholder_make_model(mm):
        return False
    make_tokens = _meaningful_make_or_type_tokens(mm)
    if not make_tokens:
        return False
    haystack = set(_model_tokens(f"{asset_name} {asset_description}"))
    return any(tok in haystack for tok in make_tokens)


def _candidate_shares_subcat_token(
    row: dict[str, Any],
    asset_name: str,
    asset_description: str = "",
) -> bool:
    sub = safe_str(row.get("subcategory"))
    if not sub:
        return False
    sub_tokens = [singularize_hierarchy_token(t) for t in _meaningful_make_or_type_tokens(sub)]
    if not sub_tokens:
        return False
    haystack = {
        singularize_hierarchy_token(t) for t in _model_tokens(f"{asset_name} {asset_description}")
    }
    return any(tok in haystack for tok in sub_tokens)


_CLEAR_WINNER_GAP = 0.08


def _row_text_agrees(row: dict[str, Any], asset_name: str, asset_description: str) -> bool:
    """True when the catalog row's own words show up in the asset name."""
    if _candidate_exact_make_model_match(row, asset_name):
        return True
    if _candidate_shares_make_token(row, asset_name, asset_description):
        return True
    return _candidate_shares_subcat_token(row, asset_name, asset_description)


def _clear_winner(
    eligible: list[dict[str, Any]],
    asset_name: str,
    asset_description: str,
) -> dict[str, Any] | None:
    """Skip the review call when the leading row agrees with the name and no other row fits better.

    A high vector score with a different product in the name still goes to the model.
    Two close scores still go to the model.
    """
    if not eligible or not asset_name:
        return None
    ranked = sorted(eligible, key=lambda row: (_score(row) or -1.0), reverse=True)
    top = ranked[0]
    if not _row_text_agrees(top, asset_name, asset_description):
        return None
    top_fit = _fit(asset_name, _row_match_text(top))
    for row in ranked[1:]:
        other_fit = _fit(asset_name, _row_match_text(row))
        if other_fit[0] >= 1 and other_fit > top_fit:
            return None
    if len(ranked) == 1:
        return top
    top_score = _score(top) or 0.0
    second_score = _score(ranked[1]) or 0.0
    if top_score - second_score >= _CLEAR_WINNER_GAP:
        return top
    return None


def _best_existing_subcategory(
    rows: list[dict[str, Any]],
    asset_name: str,
    asset_description: str,
    *,
    category_id: int | None,
    category: str | None,
) -> tuple[str | None, int | None]:
    """Use a subcategory already stored under this class when its name is in the asset."""
    best_rank: tuple[int, int, int] | None = None
    best_label: str | None = None
    best_id: int | None = None
    for row in rows:
        label = safe_str(row.get("subcategory"))
        if not label or _is_placeholder_make_model(label):
            continue
        row_cat_id = to_int_or_none(row.get("categoryid"))
        if category_id is not None and row_cat_id is not None and row_cat_id != category_id:
            continue
        if category and category_id is None:
            row_cat = safe_str(row.get("category"))
            if row_cat and not hierarchy_labels_match(row_cat, category):
                continue
        if not _candidate_shares_subcat_token(row, asset_name, asset_description):
            continue
        tokens = [
            singularize_hierarchy_token(token)
            for token in _meaningful_make_or_type_tokens(label)
        ]
        sub_id = to_int_or_none(row.get("subcategoryid"))
        rank = (len(tokens), len(normalize_hierarchy_label(label)), -(sub_id if sub_id is not None else 10**12))
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_label = label
            best_id = sub_id
    return best_label, best_id


_MAX_OFFERED_SUBCATEGORIES = 40


def _offered_subcategories(
    rows: list[dict[str, Any]],
    asset_name: str,
    asset_description: str,
    *,
    category_id: int | None,
    category: str | None,
) -> list[tuple[str, int | None]]:
    """Distinct in-scope subcategory labels. Token overlap with the asset is listed first."""
    found: dict[str, tuple[str, int | None, int]] = {}
    for row in rows:
        label = safe_str(row.get("subcategory"))
        if not label or _is_placeholder_make_model(label):
            continue
        row_cat_id = to_int_or_none(row.get("categoryid"))
        if category_id is not None and row_cat_id is not None and row_cat_id != category_id:
            continue
        if category and category_id is None:
            row_cat = safe_str(row.get("category"))
            if row_cat and not hierarchy_labels_match(row_cat, category):
                continue
        key = normalize_hierarchy_label(label)
        if not key or key in found:
            continue
        shares = (
            1 if _candidate_shares_subcat_token(row, asset_name, asset_description) else 0
        )
        found[key] = (label, to_int_or_none(row.get("subcategoryid")), shares)
    ranked = sorted(
        found.values(),
        key=lambda item: (-item[2], -len(normalize_hierarchy_label(item[0])), item[1] or 10**12),
    )
    return [(label, sub_id) for label, sub_id, _shares in ranked]


def _subcategory_named_by_model(
    raw_label: Any,
    offered: list[tuple[str, int | None]],
) -> tuple[str, int | None] | None:
    """Return the stored label when the model copied one of the offered names."""
    target = normalize_hierarchy_label(sanitize_prompt_field(raw_label, MAX_PROMPT_FIELD_LENGTH))
    if not target:
        return None
    for label, sub_id in offered:
        if normalize_hierarchy_label(label) == target:
            return label, sub_id
    return None


def _generate_wipe_master_details(
    asset_name: str,
    asset_description: str,
    asset: dict[str, Any],
    request_id: str,
    *,
    mapped_categories: list[tuple[int | None, str]] | None = None,
    existing_subcategories: list[str] | None = None,
) -> dict[str, Any]:
    """Wipe-path only: MakeModel, Model, and SubCategory in one call."""
    prompt = build_wipe_master_prompt(
        asset_name,
        asset_description,
        asset=asset,
        mapped_categories=mapped_categories,
        existing_subcategories=existing_subcategories,
    )
    data = generate_json(prompt, request_id=request_id)
    return data if isinstance(data, dict) else {}


def _candidates_above_threshold(
    candidates: list[dict[str, Any]],
    asset_name: str = "",
    asset_description: str = "",
    *,
    allow_llm_ctx: bool = False,
) -> list[dict[str, Any]]:
    """Keep strong primary hits plus MakeModel/hierarchy-rescued hits when Model is missing."""
    eligible: list[dict[str, Any]] = []
    for row in candidates:
        score = _score(row)
        if score is None:
            continue
        from_ctx_only = bool(row.get("_from_hierarchy_ctx")) and row.get("_primary_score") is None
        primary_score = _score({"score": row.get("_primary_score")}) if not from_ctx_only else None
        effective_primary = (
            primary_score if primary_score is not None else (None if from_ctx_only else score)
        )

        if effective_primary is not None and effective_primary >= MIN_MATCH_SCORE:
            eligible.append(row)
            continue

        shares_make = bool(
            asset_name and _candidate_shares_make_token(row, asset_name, asset_description)
        )
        shares_subcat = bool(
            asset_name and _candidate_shares_subcat_token(row, asset_name, asset_description)
        )
        if score >= MIN_MATCH_SCORE and (allow_llm_ctx or shares_make or shares_subcat):
            eligible.append(row)
            continue
        if (
            score >= _MIN_EXACT_MAKEMODEL_SCORE
            and asset_name
            and _candidate_exact_make_model_match(row, asset_name)
        ):
            # Exact MakeModel == AssetName (Ambulance, etc.): never miss an existing catalog row.
            eligible.append(row)
            continue
        if (
            score >= _MIN_MAKEMODEL_RESCUE_SCORE
            and shares_make
            and (allow_llm_ctx or shares_subcat)
        ):
            eligible.append(row)
    return eligible


def _complete_match_from_candidate(
    echoed: dict[str, Any],
    chosen: dict[str, Any],
    asset_name: str,
    asset_description: str,
    request_id: str,
    deadline: float | None,
    *,
    force_generate_make_model: bool = False,
    force_generate_model: bool = False,
    llm_reviewed: bool = False,
    allow_generation: bool = True,
) -> dict[str, Any]:
    """Keep taxonomy from chosen row; generate Make+Model or Model-only when missing/mismatched."""
    stored = safe_str(chosen.get("makemodel")) or ""
    need_generate = force_generate_make_model or _is_placeholder_make_model(stored)
    if not need_generate:
        stored_model_raw = safe_str(chosen.get("model"))
        stored_model_explicit_placeholder = (
            stored_model_raw is not None and _is_placeholder_make_model(stored_model_raw)
        )
        stored_model_missing = _is_placeholder_make_model(stored_model_raw)
        stored_model_mismatched = (not stored_model_missing) and (
            not _stored_model_matches_input(
                stored_model_raw or "",
                asset_name,
                asset_description,
                make_model=stored,
                sub_category=safe_str(chosen.get("subcategory")) or "",
                caller_model=safe_str(echoed.get("Model")) or "",
            )
        )
        need_generate_model = (
            force_generate_model
            or stored_model_mismatched
            or stored_model_explicit_placeholder
            or (stored_model_missing and not llm_reviewed)
            or (stored_model_missing and _has_distinct_model_code_hint(asset_name, stored))
        )
        if not need_generate_model:
            return {
                **echoed,
                "master": _master_from_candidate(
                    chosen, make_model=stored, make_model_generated="N"
                ),
                "MatchFound": "Y",
                "MakeModelGenerated": "N",
                "ModelGenerated": "N",
                "SubCategoryGenerated": "N",
                "Message": None,
            }

        if not allow_generation:
            # Found master MakeModel; do not invent Model — return catalog snapshot as-is.
            return {
                **echoed,
                "master": _master_from_candidate(
                    chosen, make_model=stored, make_model_generated="N"
                ),
                "MatchFound": "Y",
                "MakeModelGenerated": "N",
                "ModelGenerated": "N",
                "SubCategoryGenerated": "N",
                "Message": None,
            }

        if _deadline_hit(deadline):
            return {
                **echoed,
                "master": _master_from_candidate(
                    chosen,
                    make_model=stored,
                    make_model_generated="N",
                    generated_model=None,
                    replace_model=True,
                ),
                "MatchFound": "Y",
                "MakeModelGenerated": "N",
                "ModelGenerated": "N",
                "SubCategoryGenerated": "N",
                "Message": None,
            }

        try:
            model_data = _generate_model_only_details(
                asset_name,
                asset_description,
                stored,
                request_id,
            )
        except Exception as exc:
            if isinstance(exc, AssertionError):
                raise
            _log_stage_failure(request_id, "model-fill", exc)
            return {
                **echoed,
                "master": _master_from_candidate(
                    chosen,
                    make_model=stored,
                    make_model_generated="N",
                    generated_model=None,
                    replace_model=True,
                ),
                "MatchFound": "Y",
                "MakeModelGenerated": "N",
                "ModelGenerated": "N",
                "SubCategoryGenerated": "N",
                "Message": None,
            }

        proposed_model, model_generated = _normalize_generated_model_only(
            model_data.get("model"),
            stored,
        )
        if (
            proposed_model is not None
            and not stored_model_missing
            and texts_match(proposed_model, stored_model_raw)
        ):
            return {
                **echoed,
                "master": _master_from_candidate(
                    chosen, make_model=stored, make_model_generated="N"
                ),
                "MatchFound": "Y",
                "MakeModelGenerated": "N",
                "ModelGenerated": "N",
                "SubCategoryGenerated": "N",
                "Message": None,
            }

        return {
            **echoed,
            "master": _master_from_candidate(
                chosen,
                make_model=stored,
                make_model_generated="N",
                generated_model=proposed_model,
                replace_model=True,
            ),
            "MatchFound": "Y",
            "MakeModelGenerated": "N",
            "ModelGenerated": model_generated,
            "SubCategoryGenerated": "N",
            "Message": None,
        }

    if not allow_generation:
        return _generation_blocked_result(echoed)

    if _deadline_hit(deadline):
        return _error_result(echoed, MSG_TIMED_OUT)
    try:
        gen_data = _generate_make_and_model_details(asset_name, asset_description, request_id)
    except Exception as exc:
        _log_stage_failure(request_id, "select", exc)
        return _error_result(echoed, _message_for_select_exc(exc))
    proposed_make, proposed_model, model_generated = _normalize_generated_make_and_model(
        gen_data.get("make_model"),
        gen_data.get("model"),
        asset_name,
    )
    return {
        **echoed,
        "master": _master_from_candidate(
            chosen,
            make_model=proposed_make,
            make_model_generated="Y",
            generated_model=proposed_model,
            replace_model=True,
        ),
        "MatchFound": "Y",
        "MakeModelGenerated": "Y",
        "ModelGenerated": model_generated,
        "SubCategoryGenerated": "N",
        "Message": None,
    }


def _candidate_debug_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Compact candidate rows for local review logs only."""
    out: list[dict[str, Any]] = []
    for rank, row in enumerate(rows, start=1):
        out.append(
            {
                "rank": rank,
                "score": _score(row),
                "makemodel": safe_str(row.get("makemodel")),
                "makemodelid": to_int_or_none(row.get("makemodelid")),
                "model": safe_str(row.get("model")),
                "modelid": to_int_or_none(row.get("modelid")),
                "assetclass": safe_str(row.get("assetclass")),
                "category": safe_str(row.get("category") or row.get("categoryname")),
                "subcategory": safe_str(row.get("subcategory")),
                "_id": safe_str(row.get("_id")),
            }
        )
    return out


def _finish_with_debug(
    result: dict[str, Any],
    debug: dict[str, Any] | None,
) -> dict[str, Any]:
    if debug is not None:
        master = result.get("master") if isinstance(result.get("master"), dict) else None
        final_summary: dict[str, Any] = {
            "MatchFound": result.get("MatchFound"),
            "MakeModelGenerated": result.get("MakeModelGenerated"),
            "ModelGenerated": result.get("ModelGenerated"),
            "SubCategoryGenerated": result.get("SubCategoryGenerated"),
            "Message": result.get("Message"),
            "Error": result.get("Error"),
            "MakeModel": None if master is None else master.get("MakeModel"),
            "MakeModelId": None if master is None else master.get("MakeModelId"),
            "Model": None if master is None else master.get("Model"),
            "ModelId": None if master is None else master.get("ModelId"),
        }
        if master is not None and "AuditIndicator" in master:
            final_summary["AuditIndicator"] = master.get("AuditIndicator")
            final_summary["TrackingMethod"] = master.get("TrackingMethod")
            final_summary["AuditMethod"] = master.get("AuditMethod")
            final_summary["Split"] = master.get("Split")
        debug["final"] = final_summary
        maybe_log_match(debug)
    return result


def _llm_review_match(
    echoed: dict[str, Any],
    asset_name: str,
    asset_description: str,
    candidates: list[dict[str, Any]],
    request_id: str,
    deadline: float | None,
    debug: dict[str, Any] | None = None,
    *,
    probe_embedding: list[float] | None = None,
    allow_generation: bool = True,
    exact_fallback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """LLM picks among above-threshold candidates; falls back to top-score on failure.

    ``exact_fallback`` is an exact MakeModel(+Model) row. It is used only when the LLM
    rejects or fails, so an explicit LLM choice is never overridden by it.
    """
    eligible = _candidates_above_threshold(
        candidates,
        asset_name,
        asset_description,
        allow_llm_ctx=True,
    )
    if debug is not None:
        debug["eligible_for_llm"] = _candidate_debug_rows(eligible)
    if not eligible:
        if debug is not None:
            debug["decision_path"] = "llm_review→no_eligible"
        return _generated_without_master(
            echoed,
            asset_name,
            asset_description,
            request_id,
            MSG_NO_ACCEPTABLE_MATCH,
            deadline,
            scoped_candidates=candidates,
            probe_embedding=probe_embedding,
            allow_generation=allow_generation,
            debug=debug,
        )

    llm: dict[str, Any] | None = None
    try:
        if _deadline_hit(deadline):
            if debug is not None:
                debug["decision_path"] = "llm_review→timed_out"
            return _error_result(echoed, MSG_TIMED_OUT)
        prompt = build_select_candidate_prompt(asset_name, eligible, asset_description)
        llm = generate_json(prompt, request_id=request_id)
    except Exception as exc:
        _log_stage_failure(request_id, "llm-review", exc)
        logging.warning(
            "[%s] LLM review failed; falling back to top-score match",
            request_id,
        )
        if debug is not None:
            debug["llm_fallback"] = "top_score"
            debug["decision_path"] = "llm_review→fallback_top_score"
        if exact_fallback is not None:
            return _exact_catalog_match_result(echoed, exact_fallback)
        strict_eligible = _candidates_above_threshold(
            candidates,
            asset_name,
            asset_description,
            allow_llm_ctx=False,
        )
        if not strict_eligible:
            return _generated_without_master(
                echoed,
                asset_name,
                asset_description,
                request_id,
                MSG_NO_ACCEPTABLE_MATCH,
                deadline,
                scoped_candidates=candidates,
                probe_embedding=probe_embedding,
                allow_generation=allow_generation,
                debug=debug,
            )
        return _complete_match_from_candidate(
            echoed,
            _stable_master(strict_eligible),
            asset_name,
            asset_description,
            request_id,
            deadline,
            allow_generation=allow_generation,
        )

    if debug is not None:
        debug["llm_raw"] = {
            "candidate_index": (llm or {}).get("candidate_index"),
            "make_model": (llm or {}).get("make_model"),
            "make_model_generated": (llm or {}).get("make_model_generated"),
            "model_generated": (llm or {}).get("model_generated"),
        }

    index = to_int_or_none((llm or {}).get("candidate_index"))
    if index == 0:
        if exact_fallback is not None:
            if debug is not None:
                debug["decision_path"] = "llm_review→index_0_exact_make"
            return _exact_catalog_match_result(echoed, exact_fallback)
        if debug is not None:
            debug["decision_path"] = "llm_review→index_0_wipe"
        return _generated_without_master(
            echoed,
            asset_name,
            asset_description,
            request_id,
            MSG_NO_ACCEPTABLE_MATCH,
            deadline,
            scoped_candidates=candidates,
            probe_embedding=probe_embedding,
            allow_generation=allow_generation,
            debug=debug,
        )
    if index is None or index < 1 or index > len(eligible):
        logging.warning(
            "[%s] LLM review returned invalid index %s; falling back to top-score",
            request_id,
            index,
        )
        if debug is not None:
            debug["llm_fallback"] = "top_score_invalid_index"
            debug["decision_path"] = "llm_review→fallback_invalid_index"
        if exact_fallback is not None:
            return _exact_catalog_match_result(echoed, exact_fallback)
        strict_eligible = _candidates_above_threshold(
            candidates,
            asset_name,
            asset_description,
            allow_llm_ctx=False,
        )
        if not strict_eligible:
            return _generated_without_master(
                echoed,
                asset_name,
                asset_description,
                request_id,
                MSG_NO_ACCEPTABLE_MATCH,
                deadline,
                scoped_candidates=candidates,
                probe_embedding=probe_embedding,
                allow_generation=allow_generation,
                debug=debug,
            )
        return _complete_match_from_candidate(
            echoed,
            _stable_master(strict_eligible),
            asset_name,
            asset_description,
            request_id,
            deadline,
            allow_generation=allow_generation,
        )

    chosen = eligible[index - 1]
    if debug is not None:
        debug["llm_chosen"] = _candidate_debug_rows([chosen])[0]
        debug["decision_path"] = "llm_review→pick"
    flag_raw = str((llm or {}).get("make_model_generated") or "N").strip().upper()
    force_generate = flag_raw == "Y"
    model_flag_raw = str((llm or {}).get("model_generated") or "N").strip().upper()
    force_generate_model = model_flag_raw == "Y"
    return _complete_match_from_candidate(
        echoed,
        chosen,
        asset_name,
        asset_description,
        request_id,
        deadline,
        force_generate_make_model=force_generate,
        force_generate_model=force_generate_model,
        llm_reviewed=True,
        allow_generation=allow_generation,
    )


def _deadline_hit(deadline: float | None) -> bool:
    return deadline is not None and time.monotonic() >= deadline


def _scoped_query_masterdata(
    embedding: list[float],
    *,
    customer_id: int,
    asset_class_id: int | None = None,
    asset_class: str | None = None,
    category_id: int | None = None,
    category: str | None = None,
    sub_category_id: int | None = None,
    sub_category: str | None = None,
    top_k: int | None = None,
    request_id: str = "",
) -> list[dict[str, Any]]:
    """Query Pinecone within caller's exact hierarchy and post-verify hierarchy scope."""
    extra_kwargs: dict[str, Any] = {}
    if asset_class:
        extra_kwargs["asset_class"] = asset_class
    if category:
        extra_kwargs["category"] = category
    if sub_category_id is not None:
        extra_kwargs["sub_category_id"] = sub_category_id
    if sub_category:
        extra_kwargs["sub_category"] = sub_category
    if top_k is not None:
        extra_kwargs["top_k"] = top_k

    try:
        rows = query_masterdata(
            embedding,
            customer_id=customer_id,
            category_id=category_id,
            asset_class_id=asset_class_id,
            request_id=request_id,
            **extra_kwargs,
        )
    except TypeError:
        extra_kwargs.pop("top_k", None)
        rows = query_masterdata(
            embedding,
            customer_id=customer_id,
            category_id=category_id,
            asset_class_id=asset_class_id,
            request_id=request_id,
            **extra_kwargs,
        )
    # Second-layer guard (also protects mocked query_masterdata in tests).
    # Label-equivalent sibling IDs (Vehicles/2024 vs VEHICLES/1240) are allowed.
    kept: list[dict[str, Any]] = []
    for row in rows:
        row_cid = to_int_or_none(row.get("customerid"))
        effective_cid = customer_id if row_cid is None else row_cid
        if not row_matches_hierarchy_scope(
            row,
            customer_id=effective_cid,
            asset_class_id=asset_class_id,
            asset_class=asset_class,
            category_id=category_id,
            category=category,
            sub_category_id=sub_category_id,
            sub_category=sub_category,
        ):
            continue
        kept.append(row)
    return kept


def _tag_primary_scores(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        tagged = dict(row)
        tagged["_primary_score"] = _score(row)
        out.append(tagged)
    return out


def _tag_context_scores(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        tagged = dict(row)
        tagged["_from_hierarchy_ctx"] = True
        out.append(tagged)
    return out


def _build_hierarchy_ctx_prefix(
    *,
    asset_class: str | None,
    asset_class_id: int | None,
    category: str | None,
    category_id: int | None,
    sub_category: str | None,
    scoped_candidates: list[dict[str, Any]],
) -> str:
    """Build hierarchy context prefix for secondary retrieval without biasing multi-category classes."""
    eff_class = asset_class
    eff_cat = category
    if not eff_class and asset_class_id is not None and scoped_candidates:
        names = {c for r in scoped_candidates if (c := safe_str(r.get("assetclass"))) is not None}
        if len(names) == 1:
            eff_class = next(iter(names))

    if not eff_cat and scoped_candidates:
        if category_id is not None:
            cat_names = {
                c
                for r in scoped_candidates
                if (c := safe_str(r.get("category") or r.get("categoryname"))) is not None
            }
            if len(cat_names) == 1:
                eff_cat = next(iter(cat_names))
        elif eff_class or asset_class_id is not None:
            # Include mapped Category ONLY when all scoped hits share a single mapped Category;
            # when multiple Categories are mapped under AssetClass, leave Category open so all compete.
            links = _extract_hierarchy_links(scoped_candidates)
            unique_cats = {
                (lnk[2], normalize_hierarchy_label(lnk[3]))
                for lnk in links
                if lnk[2] is not None or lnk[3]
            }
            if len(unique_cats) == 1:
                eff_cat = next(
                    (lnk[3] for lnk in links if lnk[3]),
                    None,
                )

    return " ".join(x for x in (eff_class, eff_cat, sub_category) if x)


def _enforce_output_hierarchy_invariant(
    result: dict[str, Any],
    *,
    echoed: dict[str, Any],
    asset_name: str,
    asset_description: str,
    asset_class_id: int | None,
    asset_class: str | None,
    category_id: int | None,
    category: str | None,
    sub_category_id: int | None,
    sub_category: str | None,
    scoped_candidates: list[dict[str, Any]],
    probe_embedding: list[float] | None,
    item_id: str,
    deadline: float | None,
    allow_generation: bool = True,
) -> dict[str, Any]:
    """Final defense-in-depth invariant: master output MUST never break caller hierarchy."""
    master = result.get("master")
    if not isinstance(master, dict) or result.get("Error"):
        return result

    violated = False
    # Caller IDs are strict. Text labels are also enforced when provided.
    if asset_class_id is not None and to_int_or_none(master.get("AssetClassId")) not in (
        None,
        asset_class_id,
    ):
        violated = True
    if (
        asset_class
        and master.get("AssetClass")
        and not hierarchy_labels_match(master.get("AssetClass"), asset_class)
    ):
        violated = True
    if category_id is not None and to_int_or_none(master.get("CategoryId")) not in (
        None,
        category_id,
    ):
        violated = True
    if (
        category
        and master.get("Category")
        and not hierarchy_labels_match(master.get("Category"), category)
    ):
        violated = True
    if result.get("MatchFound") == "Y":
        if (
            sub_category_id is not None
            and to_int_or_none(master.get("SubCategoryId")) != sub_category_id
        ):
            violated = True
        if sub_category and not hierarchy_labels_match(master.get("SubCategory"), sub_category):
            violated = True

    if not violated:
        return result

    logging.error(
        "[%s] Output hierarchy invariant blocked out-of-scope recommendation; regenerating in-scope",
        item_id,
    )
    return _generated_without_master(
        echoed,
        asset_name,
        asset_description,
        item_id,
        MSG_NO_ACCEPTABLE_MATCH,
        deadline,
        scoped_candidates=scoped_candidates,
        probe_embedding=probe_embedding,
        allow_generation=allow_generation,
    )


def match_one_asset(
    asset: dict[str, Any],
    *,
    customer_id: int,
    request_id: str,
    deadline: float | None = None,
    primary_embedding: list[float] | None = None,
) -> dict[str, Any]:
    echoed = _echo_input(asset, customer_id)
    generation_config, generation_config_error = _parse_generation_config(asset)
    if generation_config_error:
        return _error_result(echoed, generation_config_error)
    # Same gate under both names. N searches master and does not invent.
    echoed["GenerationConfig"] = generation_config
    echoed["NewMasterCreationAllowed"] = generation_config
    allow_generation = generation_config == "Y"

    asset_class_id, asset_class_id_error = _require_asset_class_id(asset)
    if asset_class_id_error:
        return _error_result(echoed, asset_class_id_error)
    echoed["AssetClassId"] = asset_class_id

    category_error = _require_category_for_subcategory(asset)
    if category_error:
        return _error_result(echoed, category_error)

    asset_name = normalize_text(asset.get("AssetName"))
    if not asset_name:
        return _error_result(echoed, MSG_ASSET_NAME_REQUIRED)
    if len(asset_name) > MAX_ASSET_NAME_LENGTH:
        return _error_result(echoed, MSG_ASSET_NAME_TOO_LONG)

    supplied = _caller_supplied_master(asset)
    if supplied is not None:
        # Class, category, subcategory, and make are already on the row.
        # Do not embed, search, review, or generate.
        return _caller_supplied_result(echoed, supplied)

    if _deadline_hit(deadline):
        return _error_result(echoed, MSG_TIMED_OUT)

    # Optional; empty/whitespace treated as absent. Overlong text is truncated in
    # build_embed_query / prompt builders (do not fail the item).
    asset_description = normalize_text(asset.get("AssetDescription"))

    asset_class = safe_str(asset.get("AssetClass"))
    category = safe_str(asset.get("Category"))
    category_id = to_int_or_none(asset.get("CategoryId"))
    sub_category = safe_str(asset.get("SubCategory"))
    sub_category_id = to_int_or_none(asset.get("SubCategoryId"))

    item_id = f"{request_id}:{asset_name[:40]}"
    debug: dict[str, Any] | None = None
    if ENABLE_MATCH_DEBUG_LOG:
        debug = {
            "item_id": item_id,
            "CustomerId": customer_id,
            "GenerationConfig": generation_config,
            "AssetClass": asset_class,
            "AssetClassId": asset_class_id,
            "Category": category,
            "CategoryId": category_id,
            "SubCategory": sub_category,
            "SubCategoryId": sub_category_id,
            "AssetName": asset_name,
            "AssetDescription_raw": asset_description or None,
            "search_mode": ("combined" if USE_COMBINED_EMBED_QUERY else "two_step"),
            "USE_COMBINED_EMBED_QUERY": USE_COMBINED_EMBED_QUERY,
            "ENABLE_LLM_REVIEW": ENABLE_LLM_REVIEW,
            "embed_queries": [],
        }

    if _deadline_hit(deadline):
        return _finish_with_debug(_error_result(echoed, MSG_TIMED_OUT), debug)

    scope_kwargs = {
        "customer_id": customer_id,
        "asset_class_id": asset_class_id,
        "asset_class": asset_class,
        "category_id": category_id,
        "category": category,
        "sub_category_id": sub_category_id,
        "sub_category": sub_category,
        "request_id": item_id,
    }

    candidates: list[dict[str, Any]] = []
    probe_embedding: list[float] | None = None
    cleaned_desc_for_ctx = ""
    if USE_COMBINED_EMBED_QUERY:
        # Optional path: one embed of name + cleaned/truncated description.
        cleaned_desc_for_ctx = clean_description_for_embed(
            asset_description,
            max_length=EMBED_DESCRIPTION_MAX_LENGTH,
        )
        query_text = build_embed_query(
            asset_name,
            cleaned_desc_for_ctx or None,
            max_description_length=EMBED_DESCRIPTION_MAX_LENGTH,
            max_embed_query_length=MAX_EMBED_QUERY_LENGTH,
        )
        if debug is not None:
            debug["AssetDescription_cleaned"] = cleaned_desc_for_ctx or None
            debug["AssetDescription_for_embed"] = cleaned_desc_for_ctx or None
            debug["embed_queries"].append({"stage": "combined", "text": query_text})
        try:
            embedding = (
                primary_embedding
                if primary_embedding
                else generate_embedding(query_text, request_id=item_id)
            )
        except Exception as exc:
            _log_stage_failure(item_id, "embed", exc)
            return _finish_with_debug(_error_result(echoed, _message_for_embed_exc(exc)), debug)
        if not embedding:
            return _finish_with_debug(_error_result(echoed, MSG_EMBED_FAILED), debug)
        probe_embedding = embedding
        if _deadline_hit(deadline):
            return _finish_with_debug(_error_result(echoed, MSG_TIMED_OUT), debug)
        try:
            candidates = _tag_primary_scores(_scoped_query_masterdata(embedding, **scope_kwargs))
        except Exception as exc:
            _log_stage_failure(item_id, "pinecone", exc)
            return _finish_with_debug(_error_result(echoed, MSG_PINECONE_UNAVAILABLE), debug)
    else:
        # Default: name-first embed, optional second query with raw description.
        try:
            name_embedding = (
                primary_embedding
                if primary_embedding
                else generate_embedding(asset_name, request_id=item_id)
            )
        except Exception as exc:
            _log_stage_failure(item_id, "embed", exc)
            return _finish_with_debug(_error_result(echoed, _message_for_embed_exc(exc)), debug)
        if not name_embedding:
            return _finish_with_debug(_error_result(echoed, MSG_EMBED_FAILED), debug)
        probe_embedding = name_embedding
        if debug is not None:
            debug["embed_queries"].append({"stage": "name", "text": asset_name})

        if _deadline_hit(deadline):
            return _finish_with_debug(_error_result(echoed, MSG_TIMED_OUT), debug)
        try:
            candidates = _tag_primary_scores(
                _scoped_query_masterdata(name_embedding, **scope_kwargs)
            )
            if debug is not None:
                debug["pinecone_name_hits"] = _candidate_debug_rows(candidates)
                debug["best_score_name"] = _best_score(candidates)
            # A short product description can name the real master when the asset
            # name is only a size. Invoice text is left out so it cannot pull a
            # different product into the top hits.
            desc_useful = (
                bool(asset_description)
                and asset_description.casefold() != asset_name.casefold()
                and len(asset_description) <= 80
                and not _looks_like_invoice(asset_description)
                and (_best_score(candidates) or 0) < 0.75
            )
            if debug is not None:
                debug["desc_search_ran"] = False
                if not asset_description:
                    debug["desc_skip_reason"] = "no_desc"
                elif asset_description.casefold() == asset_name.casefold():
                    debug["desc_skip_reason"] = "desc_same_as_name"
                elif len(asset_description) > 80:
                    debug["desc_skip_reason"] = "desc_too_long"
                elif _looks_like_invoice(asset_description):
                    debug["desc_skip_reason"] = "invoice_heuristic"
                elif (_best_score(candidates) or 0) >= 0.75:
                    debug["desc_skip_reason"] = "strong_name_score"
                else:
                    debug["desc_skip_reason"] = None
            if desc_useful and not _deadline_hit(deadline):
                try:
                    query_text = build_embed_query(
                        asset_name,
                        asset_description,
                        max_description_length=MAX_ASSET_DESCRIPTION_LENGTH,
                        max_embed_query_length=MAX_EMBED_QUERY_LENGTH,
                    )
                    if debug is not None:
                        debug["embed_queries"].append(
                            {"stage": "name_plus_desc", "text": query_text}
                        )
                    desc_embedding = generate_embedding(query_text, request_id=item_id)
                    if desc_embedding:
                        described = _tag_primary_scores(
                            _scoped_query_masterdata(desc_embedding, **scope_kwargs)
                        )
                        if debug is not None:
                            debug["desc_search_ran"] = True
                            debug["desc_skip_reason"] = None
                            debug["pinecone_desc_hits"] = _candidate_debug_rows(described)
                        candidates = _merge_candidates(candidates, described)
                except Exception as exc:
                    _log_stage_failure(item_id, "description-search", exc)
        except Exception as exc:
            _log_stage_failure(item_id, "pinecone", exc)
            return _finish_with_debug(_error_result(echoed, MSG_PINECONE_UNAVAILABLE), debug)

    # Secondary hierarchy-contextualized retrieval: 90%+ of customer master vectors have
    # empty/NA Model and embed "<AssetClass> <Category> <SubCategory> <MakeModel>".
    # Including caller's hierarchy labels rescues MakeModel-only rows without leaving scope.
    # Use the master's own spelling for the caller's AssetClassId/CategoryId so "Vehicles"
    # and "VEHICLES" embed the same way (QA #3).
    hierarchy_prefix = " ".join(
        x
        for x in (
            _canonical_hierarchy_label(
                candidates, "assetclassid", "assetclass", asset_class_id, asset_class
            ),
            _canonical_hierarchy_label(candidates, "categoryid", "category", category_id, category),
            sub_category,
        )
        if x
    )
    if (
        hierarchy_prefix
        and (not candidates or (_best_score(candidates) or 0) < 0.78)
        and not _deadline_hit(deadline)
    ):
        try:
            ctx_head = f"{hierarchy_prefix} {asset_name}"
            ctx_query = build_embed_query(
                ctx_head,
                cleaned_desc_for_ctx or None,
                max_description_length=EMBED_DESCRIPTION_MAX_LENGTH,
                max_embed_query_length=MAX_EMBED_QUERY_LENGTH,
            )
            if debug is not None:
                debug["embed_queries"].append({"stage": "hierarchy_ctx", "text": ctx_query})
            ctx_embedding = generate_embedding(ctx_query, request_id=item_id)
            if ctx_embedding:
                ctx_hits = _tag_context_scores(
                    _scoped_query_masterdata(ctx_embedding, **scope_kwargs)
                )
                candidates = _merge_candidates(candidates, ctx_hits)
        except Exception as exc:
            _log_stage_failure(item_id, "hierarchy-ctx-search", exc)

    if debug is not None:
        debug["candidates_merged"] = _candidate_debug_rows(candidates)
        debug["best_score_final"] = _best_score(candidates)

    # The review prompt rejects a name that does not mention the subcategory.
    # An exact stored make under the caller's class and category is still that catalog row.
    exact_make = _pick_exact_catalog_make(
        candidates,
        asset_name,
        sub_category_id=sub_category_id,
        sub_category=sub_category,
        caller_model=safe_str(echoed.get("Model")),
    )
    if exact_make is not None and not ENABLE_LLM_REVIEW:
        if debug is not None:
            debug["decision_path"] = "exact_make"
        return _finish_with_debug(_exact_catalog_match_result(echoed, exact_make), debug)

    if not candidates:
        if debug is not None:
            debug["decision_path"] = "no_candidates"
        return _finish_with_debug(
            _generated_without_master(
                echoed,
                asset_name,
                asset_description,
                item_id,
                MSG_NO_CANDIDATES,
                deadline,
                probe_embedding=probe_embedding,
                allow_generation=allow_generation,
                debug=debug,
            ),
            debug,
        )

    # Optional enhancement: LLM reviews all above-threshold / MakeModel-rescued candidates.
    if ENABLE_LLM_REVIEW:
        eligible = _candidates_above_threshold(
            candidates,
            asset_name,
            asset_description,
            allow_llm_ctx=True,
        )
        winner = _clear_winner(eligible, asset_name, asset_description)
        if winner is not None:
            if debug is not None:
                debug["decision_path"] = "clear_winner"
            return _finish_with_debug(
                _complete_match_from_candidate(
                    echoed,
                    winner,
                    asset_name,
                    asset_description,
                    item_id,
                    deadline,
                    allow_generation=allow_generation,
                ),
                debug,
            )
        return _finish_with_debug(
            _llm_review_match(
                echoed,
                asset_name,
                asset_description,
                candidates,
                item_id,
                deadline,
                debug=debug,
                probe_embedding=probe_embedding,
                allow_generation=allow_generation,
                exact_fallback=exact_make,
            ),
            debug,
        )

    eligible = _candidates_above_threshold(
        candidates,
        asset_name,
        asset_description,
        allow_llm_ctx=False,
    )
    if not eligible:
        if debug is not None:
            debug["decision_path"] = "below_threshold"
        return _finish_with_debug(
            _generated_without_master(
                echoed,
                asset_name,
                asset_description,
                item_id,
                MSG_NO_ACCEPTABLE_MATCH,
                deadline,
                scoped_candidates=candidates,
                probe_embedding=probe_embedding,
                allow_generation=allow_generation,
                debug=debug,
            ),
            debug,
        )

    chosen = _stable_master(eligible)
    if debug is not None:
        debug["decision_path"] = "top_score"
        debug["top_score_chosen"] = _candidate_debug_rows([chosen])[0]
    return _finish_with_debug(
        _complete_match_from_candidate(
            echoed,
            chosen,
            asset_name,
            asset_description,
            item_id,
            deadline,
            allow_generation=allow_generation,
        ),
        debug,
    )


def _parse_body(req: func.HttpRequest) -> dict[str, Any]:
    try:
        body = req.get_json()
    except ValueError as exc:
        raise ValueError("Request body must be JSON") from exc
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object")
    return body


def _normalize_work_items(
    body: dict[str, Any],
) -> tuple[list[tuple[int, dict[str, Any]]], str | None]:
    """Build ordered (customer_id, asset) jobs from Option A ``requests`` or legacy shape.

    Returns (work_items, error_message). error_message set => HTTP 400.
    Each job keeps its own customer_id so Pinecone never mixes customers.
    """
    work: list[tuple[int, dict[str, Any]]] = []

    if "requests" in body and body.get("requests") is not None:
        groups = body.get("requests")
        if not isinstance(groups, list) or not groups:
            return [], "requests must be a non-empty array"

        for g_idx, group in enumerate(groups):
            if not isinstance(group, dict):
                return [], f"requests[{g_idx}] must be an object"
            customer_id = to_int_or_none(group.get("CustomerId"))
            if customer_id is None:
                return [], f"requests[{g_idx}].CustomerId is required"
            assets = group.get("assets")
            if not isinstance(assets, list) or not assets:
                return [], f"requests[{g_idx}].assets must be a non-empty array"
            for a_idx, asset in enumerate(assets):
                if not isinstance(asset, dict):
                    return [], f"requests[{g_idx}].assets[{a_idx}] must be an object"
                stamped, flag_error = _apply_group_creation_flag(asset, group)
                if flag_error:
                    return [], f"requests[{g_idx}].{flag_error}"
                work.append((customer_id, stamped))
    else:
        # Legacy: single CustomerId + assets (same isolation; one customer for all rows).
        customer_id = to_int_or_none(body.get("CustomerId"))
        if customer_id is None:
            return [], "CustomerId is required (or send requests[])"
        assets = body.get("assets")
        if not isinstance(assets, list) or not assets:
            return [], "assets must be a non-empty array"
        for a_idx, asset in enumerate(assets):
            if not isinstance(asset, dict):
                return [], f"assets[{a_idx}] must be an object"
            stamped, flag_error = _apply_group_creation_flag(asset, body)
            if flag_error:
                return [], flag_error
            work.append((customer_id, stamped))

    if len(work) > MAX_ASSETS_PER_REQUEST:
        return [], f"At most {MAX_ASSETS_PER_REQUEST} assets allowed per request"

    return work, None


def _store_finished(
    future: Any,
    idx: int,
    work: list[tuple[int, dict[str, Any]]],
    results_slot: list[dict[str, Any] | None],
    request_id: str,
) -> None:
    if results_slot[idx] is not None or not future.done() or future.cancelled():
        return
    customer_id, asset = work[idx]
    try:
        results_slot[idx] = future.result()
    except Exception as exc:
        _log_stage_failure(f"{request_id}:worker[{idx}]", "pipeline", exc)
        results_slot[idx] = _error_result(
            _echo_input(asset, customer_id),
            MSG_PIPELINE_ERROR,
        )


def _primary_embed_text(asset: dict[str, Any]) -> str | None:
    """Text for the first embedding. None when the row will fail before search."""
    if _caller_supplied_master(asset) is not None:
        return None
    if _require_asset_class_id(asset)[1]:
        return None
    if _require_category_for_subcategory(asset):
        return None
    asset_name = normalize_text(asset.get("AssetName"))
    if not asset_name or len(asset_name) > MAX_ASSET_NAME_LENGTH:
        return None
    if not USE_COMBINED_EMBED_QUERY:
        return asset_name
    cleaned = clean_description_for_embed(
        normalize_text(asset.get("AssetDescription")),
        max_length=EMBED_DESCRIPTION_MAX_LENGTH,
    )
    return build_embed_query(
        asset_name,
        cleaned or None,
        max_description_length=EMBED_DESCRIPTION_MAX_LENGTH,
        max_embed_query_length=MAX_EMBED_QUERY_LENGTH,
    )


def _run_work_items(
    work: list[tuple[int, dict[str, Any]]],
    *,
    request_id: str,
) -> list[dict[str, Any]]:
    """Match each asset with its own customer_id; preserve input order in flat results.

    Stops waiting at ``BATCH_DEADLINE_SEC`` and fills unfinished rows in place, so the
    host timeout is not what ends the request.
    """
    results_slot: list[dict[str, Any] | None] = [None] * len(work)
    workers = max(1, min(MAX_PARALLEL_ITEMS, len(work)))
    deadline = time.monotonic() + BATCH_DEADLINE_SEC
    primary_vectors: dict[int, list[float]] = {}
    embed_texts: list[str] = []
    embed_indexes: list[int] = []
    for idx, (_customer_id, asset) in enumerate(work):
        text = _primary_embed_text(asset)
        if text:
            embed_texts.append(text)
            embed_indexes.append(idx)
    if len(embed_texts) > 1:
        try:
            vectors = generate_embeddings(embed_texts, request_id=request_id)
            primary_vectors = dict(zip(embed_indexes, vectors, strict=True))
        except Exception as exc:
            _log_stage_failure(request_id, "embed-batch", exc)
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = {
        pool.submit(
            match_one_asset,
            asset,
            customer_id=customer_id,
            request_id=request_id,
            deadline=deadline,
            primary_embedding=primary_vectors.get(idx),
        ): idx
        for idx, (customer_id, asset) in enumerate(work)
    }
    try:
        for future in as_completed(futures, timeout=max(0.0, deadline - time.monotonic())):
            _store_finished(future, futures[future], work, results_slot, request_id)
    except TimeoutError:
        logging.warning(
            "[%s] batch deadline %.0fs exceeded",
            request_id,
            BATCH_DEADLINE_SEC,
        )
    for future, idx in futures.items():
        _store_finished(future, idx, work, results_slot, request_id)
    timed_out = 0
    for future, idx in futures.items():
        if results_slot[idx] is not None:
            continue
        future.cancel()
        _store_finished(future, idx, work, results_slot, request_id)
        if results_slot[idx] is None:
            customer_id, asset = work[idx]
            results_slot[idx] = _error_result(
                _echo_input(asset, customer_id),
                MSG_TIMED_OUT,
            )
            timed_out += 1
    pool.shutdown(wait=False, cancel_futures=True)
    if timed_out:
        logging.warning("[%s] %s asset(s) marked timed out", request_id, timed_out)
    return [item for item in results_slot if item is not None]


def _http_status_for_results(results: list[dict[str, Any]]) -> int:
    """503 only when every row failed because an upstream call or the deadline did."""
    if results and all(item.get("Message") in _UPSTREAM_MESSAGES for item in results):
        return 503
    return 200


def run_asset_master_match(req: func.HttpRequest) -> func.HttpResponse:
    request_id = str(uuid.uuid4())[:8]
    logging.info("[%s] asset_master_match received", request_id)

    try:
        body = _parse_body(req)
    except ValueError as exc:
        return _json_response({"request_id": request_id, "error": str(exc)}, status=400)

    work, err = _normalize_work_items(body)
    if err:
        return _json_response({"request_id": request_id, "error": err}, status=400)

    results = _run_work_items(work, request_id=request_id)

    # Main-thread summary for Postman/debug (worker logs can be dropped by the host).
    for idx, item in enumerate(results):
        if item and item.get("Error"):
            logging.error(
                "[%s] assets[%s] Error Message=%s CustomerId=%s AssetName=%r",
                request_id,
                idx,
                item.get("Message"),
                item.get("CustomerId"),
                item.get("AssetName"),
            )

    # Each row echoes its own CustomerId (no mixed top-level id).
    return _json_response(
        {"request_id": request_id, "results": results},
        status=_http_status_for_results(results),
    )
