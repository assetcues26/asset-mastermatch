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
from asset_master_match.services.billing_ledger import record as record_billing
from asset_master_match.utils.helpers import (
    hierarchy_labels_match,
    normalize_hierarchy_label,
    pinecone_text_variants,
    safe_str,
    to_int_or_none,
)

_index = None
_index_lock = threading.Lock()

_HIERARCHY_CACHE_TTL_SEC = 300.0
_hierarchy_cache: dict[tuple[int, int], tuple[float, list[dict[str, Any]]]] = {}
_hierarchy_cache_lock = threading.Lock()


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


def _record_pinecone_query(results: Any) -> None:
    usage = results.get("usage") if isinstance(results, dict) else getattr(results, "usage", None)
    read_units = None
    if isinstance(usage, dict):
        read_units = usage.get("read_units", usage.get("readUnits"))
    elif usage is not None:
        read_units = getattr(usage, "read_units", None)
        if read_units is None:
            read_units = getattr(usage, "readUnits", None)
    record_billing(
        component="pinecone_query",
        read_units=read_units,
        usage_missing=read_units is None,
    )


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
    asset_class_ids: list[int] | None = None,
    category_ids: list[int] | None = None,
) -> dict[str, Any]:
    """Always filter customerid; enforce AssetClass -> Category -> SubCategory hierarchy when given.

    When sibling ID lists are provided (same normalized label under the customer), use `$in`
    so duplicate taxonomies like VEHICLES(1240) / Vehicles(2024) are searched together.

    tenantid is intentionally ignored.
    """
    clauses: list[dict[str, Any]] = [{"customerid": {"$eq": customer_id}}]

    if category_ids:
        if len(category_ids) == 1:
            clauses.append({"categoryid": {"$eq": category_ids[0]}})
        else:
            clauses.append({"categoryid": {"$in": list(category_ids)}})
    elif category_id is not None:
        clauses.append({"categoryid": {"$eq": category_id}})
    elif safe_str(category):
        clause = _text_filter_clause("category", category)
        if clause is not None:
            clauses.append(clause)

    if asset_class_ids:
        if len(asset_class_ids) == 1:
            clauses.append({"assetclassid": {"$eq": asset_class_ids[0]}})
        else:
            clauses.append({"assetclassid": {"$in": list(asset_class_ids)}})
    elif asset_class_id is not None:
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
    asset_class_ids: list[int] | None = None,
    category_ids: list[int] | None = None,
) -> bool:
    """Hierarchy guard.

    IDs are strict when provided by the caller. Text-only scopes may use sibling ID lists
    discovered from the same normalized label (e.g. Vehicles / VEHICLES) when no ID was sent.
    """
    if to_int_or_none(row.get("customerid")) != customer_id:
        return False

    row_class_id = to_int_or_none(row.get("assetclassid"))
    # Caller AssetClassId always wins — never accept another AssetClassId.
    if asset_class_id is not None and row_class_id != asset_class_id:
        return False
    if asset_class_ids and row_class_id not in set(asset_class_ids):
        if not (
            safe_str(asset_class) and hierarchy_labels_match(row.get("assetclass"), asset_class)
        ):
            return False
    elif (
        asset_class_id is None
        and safe_str(asset_class)
        and not hierarchy_labels_match(row.get("assetclass"), asset_class)
    ):
        return False

    row_cat = row.get("category") or row.get("categoryname")
    row_cat_id = to_int_or_none(row.get("categoryid"))
    # Caller CategoryId always wins — never accept another CategoryId.
    if category_id is not None and row_cat_id != category_id:
        return False
    if category_ids and row_cat_id not in set(category_ids):
        if not (safe_str(category) and hierarchy_labels_match(row_cat, category)):
            return False
    elif (
        category_id is None and safe_str(category) and not hierarchy_labels_match(row_cat, category)
    ):
        return False

    if sub_category_id is not None and to_int_or_none(row.get("subcategoryid")) != sub_category_id:
        return False
    return not (
        safe_str(sub_category) and not hierarchy_labels_match(row.get("subcategory"), sub_category)
    )


def _supplement_taxonomy_by_labels(
    index: Any,
    probe_vector: list[float],
    *,
    customer_id: int,
    asset_class: str | None,
    category: str | None,
) -> list[dict[str, Any]]:
    """Pull more rows via label variants so duplicate ID trees (Vehicles/VEHICLES) are both visible."""
    rows: list[dict[str, Any]] = []
    if safe_str(asset_class):
        clause = _text_filter_clause("assetclass", asset_class)
        if clause is not None:
            res = index.query(
                vector=probe_vector,
                top_k=200,
                filter={"$and": [{"customerid": {"$eq": customer_id}}, clause]},
                include_metadata=True,
                timeout=PINECONE_CALL_TIMEOUT_SEC,
            )
            _record_pinecone_query(res)
            rows.extend(_matches_from_response(res))
    if safe_str(category):
        clause = _text_filter_clause("category", category)
        if clause is not None:
            res = index.query(
                vector=probe_vector,
                top_k=200,
                filter={"$and": [{"customerid": {"$eq": customer_id}}, clause]},
                include_metadata=True,
                timeout=PINECONE_CALL_TIMEOUT_SEC,
            )
            _record_pinecone_query(res)
            rows.extend(_matches_from_response(res))
    return rows


def resolve_sibling_hierarchy_ids(
    taxonomy_rows: list[dict[str, Any]],
    *,
    asset_class_id: int | None = None,
    asset_class: str | None = None,
    category_id: int | None = None,
    category: str | None = None,
) -> tuple[list[int] | None, list[int] | None, str | None, str | None]:
    """Expand caller AssetClass/Category IDs to all same-normalized-label siblings for a customer.

    Returns (asset_class_ids, category_ids, resolved_asset_class_text, resolved_category_text).
    """
    class_labels: set[str] = set()
    if safe_str(asset_class):
        class_labels.add(normalize_hierarchy_label(asset_class))
    if asset_class_id is not None:
        for r in taxonomy_rows:
            if to_int_or_none(r.get("assetclassid")) == asset_class_id:
                label = normalize_hierarchy_label(r.get("assetclass"))
                if label:
                    class_labels.add(label)

    resolved_class_text = safe_str(asset_class)
    if resolved_class_text is None and class_labels:
        # Prefer a human label from taxonomy for the seed id.
        for r in taxonomy_rows:
            if (
                asset_class_id is not None
                and to_int_or_none(r.get("assetclassid")) == asset_class_id
            ):
                resolved_class_text = safe_str(r.get("assetclass"))
                if resolved_class_text:
                    break
        if resolved_class_text is None:
            for r in taxonomy_rows:
                if normalize_hierarchy_label(r.get("assetclass")) in class_labels:
                    resolved_class_text = safe_str(r.get("assetclass"))
                    if resolved_class_text:
                        break

    asset_class_ids: set[int] = set()
    if asset_class_id is not None:
        asset_class_ids.add(asset_class_id)
    if class_labels:
        for r in taxonomy_rows:
            if normalize_hierarchy_label(r.get("assetclass")) in class_labels:
                cid = to_int_or_none(r.get("assetclassid"))
                if cid is not None:
                    asset_class_ids.add(cid)

    cat_labels: set[str] = set()
    if safe_str(category):
        cat_labels.add(normalize_hierarchy_label(category))
    if category_id is not None:
        for r in taxonomy_rows:
            if to_int_or_none(r.get("categoryid")) != category_id:
                continue
            if asset_class_ids and to_int_or_none(r.get("assetclassid")) not in asset_class_ids:
                # Still accept the seed category label even if parent class sample is incomplete.
                pass
            label = normalize_hierarchy_label(r.get("category") or r.get("categoryname"))
            if label:
                cat_labels.add(label)

    resolved_cat_text = safe_str(category)
    if resolved_cat_text is None and cat_labels:
        for r in taxonomy_rows:
            if category_id is not None and to_int_or_none(r.get("categoryid")) == category_id:
                resolved_cat_text = safe_str(r.get("category") or r.get("categoryname"))
                if resolved_cat_text:
                    break

    category_ids: set[int] = set()
    if category_id is not None:
        category_ids.add(category_id)
    if cat_labels:
        for r in taxonomy_rows:
            r_cat = normalize_hierarchy_label(r.get("category") or r.get("categoryname"))
            if r_cat not in cat_labels:
                continue
            if asset_class_ids:
                r_class = to_int_or_none(r.get("assetclassid"))
                r_class_label = normalize_hierarchy_label(r.get("assetclass"))
                if r_class not in asset_class_ids and r_class_label not in class_labels:
                    continue
            cid = to_int_or_none(r.get("categoryid"))
            if cid is not None:
                category_ids.add(cid)

    out_class_ids = sorted(asset_class_ids) if asset_class_ids else None
    out_cat_ids = sorted(category_ids) if category_ids else None
    return out_class_ids, out_cat_ids, resolved_class_text, resolved_cat_text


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


def _matches_from_response(results: Any) -> list[dict[str, Any]]:
    if isinstance(results, dict):
        matches = results.get("matches", []) or []
    else:
        matches = getattr(results, "matches", None) or []
    return [_row_from_match(m) for m in matches]


def _customer_taxonomy_rows(
    index: Any,
    customer_id: int,
    probe_vector: list[float],
) -> list[dict[str, Any]]:
    """Return cached sample of customer metadata rows to resolve text labels -> exact IDs."""
    cache_key = (id(index), customer_id)
    now = time.monotonic()
    with _hierarchy_cache_lock:
        cached = _hierarchy_cache.get(cache_key)
        if cached is not None and (now - cached[0]) < _HIERARCHY_CACHE_TTL_SEC:
            return cached[1]

    res = index.query(
        vector=probe_vector,
        top_k=1000,
        filter={"customerid": {"$eq": customer_id}},
        include_metadata=True,
        timeout=PINECONE_CALL_TIMEOUT_SEC,
    )
    _record_pinecone_query(res)
    rows = _matches_from_response(res)
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for r in rows:
        sig = (
            to_int_or_none(r.get("assetclassid")),
            safe_str(r.get("assetclass")),
            to_int_or_none(r.get("categoryid")),
            safe_str(r.get("category") or r.get("categoryname")),
        )
        if sig in seen:
            continue
        seen.add(sig)
        deduped.append(r)

    with _hierarchy_cache_lock:
        _hierarchy_cache[cache_key] = (now, deduped)
    return deduped


def _build_resolved_id_filter(
    taxonomy_rows: list[dict[str, Any]],
    *,
    customer_id: int,
    asset_class_id: int | None,
    asset_class: str | None,
    category_id: int | None,
    category: str | None,
    sub_category_id: int | None,
    asset_class_ids: list[int] | None = None,
    category_ids: list[int] | None = None,
) -> dict[str, Any] | None:
    """Resolve text-only AssetClass/Category to sibling ID sets. Caller IDs stay strict."""
    # Never expand away from an explicit caller AssetClassId / CategoryId.
    if asset_class_id is not None or category_id is not None:
        return build_metadata_filter(
            customer_id,
            category_id=category_id,
            asset_class_id=asset_class_id,
            sub_category_id=sub_category_id,
        )

    exp_class_ids, exp_cat_ids, _, _ = resolve_sibling_hierarchy_ids(
        taxonomy_rows,
        asset_class_id=None,
        asset_class=asset_class,
        category_id=None,
        category=category,
    )
    if asset_class_ids:
        merged = set(asset_class_ids) | set(exp_class_ids or [])
        exp_class_ids = sorted(merged) if merged else None
    if category_ids:
        merged = set(category_ids) | set(exp_cat_ids or [])
        exp_cat_ids = sorted(merged) if merged else None

    if safe_str(asset_class) and not exp_class_ids:
        return None
    if safe_str(category) and not exp_cat_ids:
        return None

    return build_metadata_filter(
        customer_id,
        asset_class=asset_class,
        category=category,
        sub_category_id=sub_category_id,
        asset_class_ids=exp_class_ids,
        category_ids=exp_cat_ids,
    )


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

    index = get_pinecone_index()
    k = top_k if top_k is not None else PINECONE_TOP_K

    # Text-only scopes may expand to same-normalized-label sibling IDs.
    # When AssetClassId / CategoryId are present, those IDs are STRICT — never cross trees.
    expanded_class_ids: list[int] | None = None
    expanded_cat_ids: list[int] | None = None
    effective_asset_class = asset_class
    effective_category = category
    text_only_class = asset_class_id is None and bool(safe_str(asset_class))
    text_only_cat = category_id is None and bool(safe_str(category))
    needs_sibling_expand = text_only_class or text_only_cat
    if needs_sibling_expand:
        tax_rows = list(_customer_taxonomy_rows(index, customer_id, embedding))
        tax_rows.extend(
            _supplement_taxonomy_by_labels(
                index,
                embedding,
                customer_id=customer_id,
                asset_class=asset_class if text_only_class else None,
                category=category if text_only_cat else None,
            )
        )
        (
            expanded_class_ids,
            expanded_cat_ids,
            resolved_class_text,
            resolved_cat_text,
        ) = resolve_sibling_hierarchy_ids(
            tax_rows,
            asset_class_id=None,
            asset_class=asset_class if text_only_class else None,
            category_id=None,
            category=category if text_only_cat else None,
        )
        if text_only_class:
            if not effective_asset_class and resolved_class_text:
                effective_asset_class = resolved_class_text
        else:
            expanded_class_ids = None
        if text_only_cat:
            if not effective_category and resolved_cat_text:
                effective_category = resolved_cat_text
        else:
            expanded_cat_ids = None

    metadata_filter = build_metadata_filter(
        customer_id,
        category_id=category_id,
        asset_class_id=asset_class_id,
        asset_class=effective_asset_class if asset_class_id is None else None,
        category=effective_category if category_id is None else None,
        sub_category_id=sub_category_id,
        sub_category=sub_category,
        asset_class_ids=expanded_class_ids if asset_class_id is None else None,
        category_ids=expanded_cat_ids if category_id is None else None,
    )

    start = time.time()
    results = index.query(
        vector=embedding,
        top_k=k,
        filter=metadata_filter,
        include_metadata=True,
        timeout=PINECONE_CALL_TIMEOUT_SEC,
    )
    _record_pinecone_query(results)
    elapsed_ms = (time.time() - start) * 1000
    candidates = _matches_from_response(results)

    has_text_only_scope = bool(
        (safe_str(effective_asset_class) and asset_class_id is None and not expanded_class_ids)
        or (safe_str(effective_category) and category_id is None and not expanded_cat_ids)
        or (safe_str(sub_category) and sub_category_id is None)
    )
    fb_had_customer_rows = False
    if not candidates and (
        has_text_only_scope or bool(expanded_class_ids) or bool(expanded_cat_ids)
    ):
        # Rescue spacing/punctuation/plural differences and sibling-id misses.
        id_only_filter = build_metadata_filter(
            customer_id,
            category_id=category_id if not expanded_cat_ids else None,
            asset_class_id=asset_class_id if not expanded_class_ids else None,
            sub_category_id=sub_category_id,
            asset_class_ids=expanded_class_ids,
            category_ids=expanded_cat_ids,
        )
        fallback_k = max(k * 6, 100)
        fb_results = index.query(
            vector=embedding,
            top_k=fallback_k,
            filter=id_only_filter,
            include_metadata=True,
            timeout=PINECONE_CALL_TIMEOUT_SEC,
        )
        _record_pinecone_query(fb_results)
        candidates = _matches_from_response(fb_results)
        fb_had_customer_rows = bool(candidates)

    def _filter_in_scope(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            row
            for row in rows
            if row_matches_hierarchy_scope(
                row,
                customer_id=customer_id,
                asset_class_id=asset_class_id,
                asset_class=effective_asset_class,
                category_id=category_id,
                category=effective_category,
                sub_category_id=sub_category_id,
                sub_category=sub_category,
                asset_class_ids=expanded_class_ids,
                category_ids=expanded_cat_ids,
            )
        ]

    # Defense in depth: drop anything outside requested hierarchy scope.
    kept = _filter_in_scope(candidates)

    # If customer has large classes that crowded out a small target AssetClass/Category in top-k,
    # resolve sibling AssetClassId/CategoryId sets from taxonomy and query that exact scope.
    if not kept and fb_had_customer_rows and needs_sibling_expand:
        tax_rows = _customer_taxonomy_rows(index, customer_id, embedding)
        resolved_filter = _build_resolved_id_filter(
            tax_rows,
            customer_id=customer_id,
            asset_class_id=asset_class_id,
            asset_class=effective_asset_class,
            category_id=category_id,
            category=effective_category,
            sub_category_id=sub_category_id,
            asset_class_ids=expanded_class_ids,
            category_ids=expanded_cat_ids,
        )
        if resolved_filter is not None:
            targeted_results = index.query(
                vector=embedding,
                top_k=max(k, 50),
                filter=resolved_filter,
                include_metadata=True,
                timeout=PINECONE_CALL_TIMEOUT_SEC,
            )
            _record_pinecone_query(targeted_results)
            kept = _filter_in_scope(_matches_from_response(targeted_results))

    if len(kept) != len(candidates) and not (
        has_text_only_scope or expanded_class_ids or expanded_cat_ids
    ):
        logging.warning(
            "[%s] Dropped %s out-of-scope Pinecone row(s)",
            request_id,
            len(candidates) - len(kept),
        )

    kept = kept[:k]
    logging.info(
        "[%s] Pinecone query %.0fms filter=%s hits=%s siblings_class=%s siblings_cat=%s",
        request_id,
        elapsed_ms,
        metadata_filter,
        len(kept),
        expanded_class_ids,
        expanded_cat_ids,
    )
    return kept
