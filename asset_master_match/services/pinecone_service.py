"""Pinecone filtered vector search for master data."""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from pinecone import Pinecone

from asset_master_match.core.config import (
    PINECONE_CALL_TIMEOUT_SEC,
    PINECONE_INDEX_NAME,
    PINECONE_TOP_K,
)
from asset_master_match.utils.helpers import (
    hierarchy_labels_match,
    pinecone_text_variants,
    safe_str,
    to_int_or_none,
)

_index = None
_index_lock = threading.Lock()


def get_pinecone_index():
    global _index
    with _index_lock:
        if _index is None:
            api_key = os.getenv("PINECONE_API_KEY")
            index_name = PINECONE_INDEX_NAME or os.getenv("PINECONE_INDEX_NAME", "")
            if not api_key:
                raise ValueError("PINECONE_API_KEY environment variable not set")
            if not index_name:
                raise ValueError("PINECONE_INDEX_NAME environment variable not set")
            pc = Pinecone(api_key=api_key)
            _index = pc.Index(index_name)
            logging.info("Pinecone index '%s' connected", index_name)
        return _index


def _text_filter_clause(field: str, value: str | None) -> dict[str, Any] | None:
    variants = pinecone_text_variants(value)
    if not variants:
        return None
    if len(variants) == 1:
        return {field: {"$eq": variants[0]}}
    return {field: {"$in": variants}}


def build_metadata_filter(
    customer_id: int,
    category_id: int | None = None,
    asset_class_id: int | None = None,
    *,
    asset_class: str | None = None,
    category: str | None = None,
    sub_category_id: int | None = None,
    sub_category: str | None = None,
) -> dict[str, Any]:
    """Always filter customerid; enforce AssetClass -> Category -> SubCategory hierarchy when given.

    tenantid is intentionally ignored.
    """
    clauses: list[dict[str, Any]] = [{"customerid": {"$eq": customer_id}}]
    if category_id is not None:
        clauses.append({"categoryid": {"$eq": category_id}})
    elif safe_str(category):
        clause = _text_filter_clause("category", category)
        if clause is not None:
            clauses.append(clause)

    if asset_class_id is not None:
        clauses.append({"assetclassid": {"$eq": asset_class_id}})
    elif safe_str(asset_class):
        clause = _text_filter_clause("assetclass", asset_class)
        if clause is not None:
            clauses.append(clause)

    if sub_category_id is not None:
        clauses.append({"subcategoryid": {"$eq": sub_category_id}})
    elif safe_str(sub_category):
        clause = _text_filter_clause("subcategory", sub_category)
        if clause is not None:
            clauses.append(clause)

    if len(clauses) == 1:
        return clauses[0]
    return {"$and": clauses}


def row_matches_hierarchy_scope(
    row: dict[str, Any],
    *,
    customer_id: int,
    asset_class_id: int | None = None,
    asset_class: str | None = None,
    category_id: int | None = None,
    category: str | None = None,
    sub_category_id: int | None = None,
    sub_category: str | None = None,
) -> bool:
    """Strict hierarchy guard: candidate must match every caller-supplied hierarchy level."""
    if to_int_or_none(row.get("customerid")) != customer_id:
        return False
    if asset_class_id is not None and to_int_or_none(row.get("assetclassid")) != asset_class_id:
        return False
    if safe_str(asset_class) and not hierarchy_labels_match(row.get("assetclass"), asset_class):
        return False
    if category_id is not None and to_int_or_none(row.get("categoryid")) != category_id:
        return False
    if safe_str(category):
        row_cat = row.get("category") or row.get("categoryname")
        if not hierarchy_labels_match(row_cat, category):
            return False
    if sub_category_id is not None and to_int_or_none(row.get("subcategoryid")) != sub_category_id:
        return False
    return not (
        safe_str(sub_category) and not hierarchy_labels_match(row.get("subcategory"), sub_category)
    )


def _match_as_dict(match: Any) -> dict[str, Any]:
    if isinstance(match, dict):
        return match
    if hasattr(match, "to_dict"):
        return match.to_dict()
    return {
        "id": getattr(match, "id", None),
        "score": getattr(match, "score", None),
        "metadata": getattr(match, "metadata", None) or {},
    }


def _row_from_match(match: Any) -> dict[str, Any]:
    data = _match_as_dict(match)
    meta = data.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = dict(meta) if meta else {}
    row = dict(meta)
    row["_id"] = data.get("id")
    row["score"] = data.get("score")
    return row


def query_masterdata(
    embedding: list[float],
    *,
    customer_id: int,
    category_id: int | None = None,
    asset_class_id: int | None = None,
    asset_class: str | None = None,
    category: str | None = None,
    sub_category_id: int | None = None,
    sub_category: str | None = None,
    top_k: int | None = None,
    request_id: str = "",
) -> list[dict[str, Any]]:
    if not embedding:
        return []

    metadata_filter = build_metadata_filter(
        customer_id,
        category_id=category_id,
        asset_class_id=asset_class_id,
        asset_class=asset_class,
        category=category,
        sub_category_id=sub_category_id,
        sub_category=sub_category,
    )
    index = get_pinecone_index()
    k = top_k if top_k is not None else PINECONE_TOP_K

    start = time.time()
    results = index.query(
        vector=embedding,
        top_k=k,
        filter=metadata_filter,
        include_metadata=True,
        timeout=PINECONE_CALL_TIMEOUT_SEC,
    )
    elapsed_ms = (time.time() - start) * 1000

    if isinstance(results, dict):
        matches = results.get("matches", []) or []
    else:
        matches = getattr(results, "matches", None) or []
    candidates = [_row_from_match(m) for m in matches]

    has_text_only_scope = bool(
        (safe_str(asset_class) and asset_class_id is None)
        or (safe_str(category) and category_id is None)
        or (safe_str(sub_category) and sub_category_id is None)
    )
    if not candidates and has_text_only_scope:
        # Rescue spacing/punctuation differences in Pinecone strings (e.g. "R & D" vs "R&D")
        # while still strictly post-filtering to the exact normalized hierarchy in Python.
        id_only_filter = build_metadata_filter(
            customer_id,
            category_id=category_id,
            asset_class_id=asset_class_id,
            sub_category_id=sub_category_id,
        )
        fallback_k = max(k * 4, 60)
        fb_results = index.query(
            vector=embedding,
            top_k=fallback_k,
            filter=id_only_filter,
            include_metadata=True,
            timeout=PINECONE_CALL_TIMEOUT_SEC,
        )
        if isinstance(fb_results, dict):
            fb_matches = fb_results.get("matches", []) or []
        else:
            fb_matches = getattr(fb_results, "matches", None) or []
        candidates = [_row_from_match(m) for m in fb_matches]

    # Defense in depth: drop anything outside requested hierarchy scope.
    kept: list[dict[str, Any]] = []
    for row in candidates:
        if not row_matches_hierarchy_scope(
            row,
            customer_id=customer_id,
            asset_class_id=asset_class_id,
            asset_class=asset_class,
            category_id=category_id,
            category=category,
            sub_category_id=sub_category_id,
            sub_category=sub_category,
        ):
            continue
        kept.append(row)

    if len(kept) != len(candidates) and not has_text_only_scope:
        logging.warning(
            "[%s] Dropped %s out-of-scope Pinecone row(s)",
            request_id,
            len(candidates) - len(kept),
        )

    kept = kept[:k]
    logging.info(
        "[%s] Pinecone query %.0fms filter=%s hits=%s",
        request_id,
        elapsed_ms,
        metadata_filter,
        len(kept),
    )
    return kept
