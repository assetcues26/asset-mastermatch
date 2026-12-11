"""Build LLM prompts for master-data selection."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from asset_master_match.core.config import MAX_ASSET_NAME_LENGTH, MAX_PROMPT_FIELD_LENGTH
from asset_master_match.core.far_rules import extract_uom_from_asset
from asset_master_match.prompts.loader import load_prompt
from asset_master_match.utils.helpers import sanitize_prompt_field, to_int_or_none


def _field(value: Any, max_length: int = MAX_PROMPT_FIELD_LENGTH) -> str:
    return sanitize_prompt_field(value, max_length)


def format_candidates_for_prompt(candidates: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for i, row in enumerate(candidates, start=1):
        lines.append(
            " | ".join(
                [
                    f"CandidateIndex={i}",
                    f"AssetClass={_field(row.get('assetclass'))}",
                    f"AssetClassId={to_int_or_none(row.get('assetclassid'))}",
                    f"Category={_field(row.get('category') or row.get('categoryname'))}",
                    f"CategoryId={to_int_or_none(row.get('categoryid'))}",
                    f"SubCategory={_field(row.get('subcategory'))}",
                    f"SubCategoryId={to_int_or_none(row.get('subcategoryid'))}",
                    f"MakeModel={_field(row.get('makemodel'))}",
                    f"MakeModelId={to_int_or_none(row.get('makemodelid'))}",
                    f"Model={_field(row.get('model'))}",
                    f"ModelId={to_int_or_none(row.get('modelid'))}",
                    f"Score={row.get('score')}",
                ]
            )
        )
    return "\n".join(lines) if lines else "(none)"


def build_select_prompt(
    asset_name: str,
    candidates: list[dict[str, Any]],
    asset_description: str = "",
) -> str:
    desc = _field(asset_description, MAX_PROMPT_FIELD_LENGTH)
    return load_prompt(
        "select_master_match.md",
        asset_name=_field(asset_name, MAX_ASSET_NAME_LENGTH) or "(empty)",
        asset_description=desc or "(none)",
        candidate_summary=format_candidates_for_prompt(candidates),
    )


def build_select_candidate_prompt(
    asset_name: str,
    candidates: list[dict[str, Any]],
    asset_description: str = "",
) -> str:
    """Select-only prompt: candidate index + whether MakeModel should be generated."""
    desc = _field(asset_description, MAX_PROMPT_FIELD_LENGTH)
    return load_prompt(
        "select_candidate.md",
        asset_name=_field(asset_name, MAX_ASSET_NAME_LENGTH) or "(empty)",
        asset_description=desc or "(none)",
        candidate_summary=format_candidates_for_prompt(candidates),
    )


def build_subcategory_prompt(
    asset_name: str,
    asset_description: str = "",
    *,
    asset_class: str = "",
    category: str = "",
) -> str:
    desc = _field(asset_description, MAX_PROMPT_FIELD_LENGTH)
    return load_prompt(
        "recommend_subcategory.md",
        asset_class=_field(asset_class, MAX_PROMPT_FIELD_LENGTH) or "(none)",
        category=_field(category, MAX_PROMPT_FIELD_LENGTH) or "(none)",
        asset_name=_field(asset_name, MAX_ASSET_NAME_LENGTH) or "(empty)",
        asset_description=desc or "(none)",
    )


def build_make_and_model_prompt(
    asset_name: str,
    asset_description: str = "",
) -> str:
    """Partial-match prompt: split Make (make_model) and Model (model) in one call."""
    desc = _field(asset_description, MAX_PROMPT_FIELD_LENGTH)
    return load_prompt(
        "generate_make_and_model.md",
        asset_name=_field(asset_name, MAX_ASSET_NAME_LENGTH) or "(empty)",
        asset_description=desc or "(none)",
    )


def build_model_only_prompt(
    asset_name: str,
    asset_description: str = "",
    *,
    make_model: str = "",
) -> str:
    """Model-only prompt when MakeModel matched master but Model is missing or mismatched."""
    desc = _field(asset_description, MAX_PROMPT_FIELD_LENGTH)
    return load_prompt(
        "generate_model_only.md",
        make_model=_field(make_model, MAX_PROMPT_FIELD_LENGTH) or "(none)",
        asset_name=_field(asset_name, MAX_ASSET_NAME_LENGTH) or "(empty)",
        asset_description=desc or "(none)",
    )


def format_asset_context_for_prompt(asset: Mapping[str, Any] | None) -> str:
    """Format optional Cost/Count/UOM/Category/AssetClass hints for wipe-path generation."""
    if not isinstance(asset, Mapping):
        return "(none)"
    parts: list[str] = []
    for key in ("AssetClass", "Category", "AssetType", "Cost", "Count"):
        val = asset.get(key)
        if val is None or isinstance(val, bool):
            continue
        rendered = _field(val, MAX_PROMPT_FIELD_LENGTH)
        if rendered:
            parts.append(f"{key}={rendered}")
    uom = extract_uom_from_asset(asset)
    if uom:
        parts.append(f"UOM={_field(uom, MAX_PROMPT_FIELD_LENGTH)}")
    return " | ".join(parts) if parts else "(none)"


def build_wipe_master_prompt(
    asset_name: str,
    asset_description: str = "",
    *,
    asset: Mapping[str, Any] | None = None,
    mapped_categories: list[tuple[int | None, str]] | None = None,
    existing_subcategories: list[str] | None = None,
) -> str:
    """One wipe call: MakeModel, Model, and SubCategory. Audit and split stay in code."""
    desc = _field(asset_description, MAX_PROMPT_FIELD_LENGTH)
    if mapped_categories:
        cat_lines = [
            f"{idx}: {_field(cat_name, MAX_PROMPT_FIELD_LENGTH)} (CategoryId={cat_id})"
            for idx, (cat_id, cat_name) in enumerate(mapped_categories, start=1)
        ]
        mapped_str = "\n".join(cat_lines)
    else:
        mapped_str = "(none)"
    if existing_subcategories:
        sub_str = "\n".join(
            _field(label, MAX_PROMPT_FIELD_LENGTH)
            for label in existing_subcategories
            if _field(label, MAX_PROMPT_FIELD_LENGTH)
        )
    else:
        sub_str = ""
    asset_class = ""
    category = ""
    if isinstance(asset, Mapping):
        asset_class = _field(asset.get("AssetClass"), MAX_PROMPT_FIELD_LENGTH)
        category = _field(asset.get("Category"), MAX_PROMPT_FIELD_LENGTH)
    return load_prompt(
        "generate_wipe_master.md",
        asset_name=_field(asset_name, MAX_ASSET_NAME_LENGTH) or "(empty)",
        asset_description=desc or "(none)",
        asset_class=asset_class or "(none)",
        category=category or "(none)",
        asset_context=format_asset_context_for_prompt(asset),
        mapped_categories=mapped_str,
        existing_subcategories=sub_str or "(none)",
    )
