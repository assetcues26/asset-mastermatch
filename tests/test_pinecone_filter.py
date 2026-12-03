"""Pinecone metadata filter rules."""

from asset_master_match.services import pinecone_service
from asset_master_match.services.pinecone_service import (
    build_metadata_filter,
    query_masterdata,
    resolve_sibling_hierarchy_ids,
    row_matches_hierarchy_scope,
)


def test_filter_customer_only():
    assert build_metadata_filter(1004) == {"customerid": {"$eq": 1004}}


def test_filter_customer_and_category():
    assert build_metadata_filter(1004, category_id=1039) == {
        "$and": [
            {"customerid": {"$eq": 1004}},
            {"categoryid": {"$eq": 1039}},
        ]
    }


def test_filter_customer_and_asset_class():
    assert build_metadata_filter(1004, asset_class_id=1107) == {
        "$and": [
            {"customerid": {"$eq": 1004}},
            {"assetclassid": {"$eq": 1107}},
        ]
    }


def test_filter_all_three():
    assert build_metadata_filter(1004, category_id=1039, asset_class_id=1107) == {
        "$and": [
            {"customerid": {"$eq": 1004}},
            {"categoryid": {"$eq": 1039}},
            {"assetclassid": {"$eq": 1107}},
        ]
    }


def test_filter_never_includes_tenantid():
    filt = build_metadata_filter(1004, category_id=1, asset_class_id=2)
    blob = str(filt)
    assert "tenantid" not in blob


def test_query_passes_timeout(monkeypatch):
    seen: dict = {}

    class _Index:
        def query(self, **kwargs):
            seen.update(kwargs)
            return {"matches": []}

    monkeypatch.setattr(pinecone_service, "get_pinecone_index", lambda: _Index())
    monkeypatch.setattr(pinecone_service, "PINECONE_CALL_TIMEOUT_SEC", 10)
    assert query_masterdata([0.1, 0.2], customer_id=1004, request_id="t") == []
    assert seen["timeout"] == 10
    assert seen["top_k"] == pinecone_service.PINECONE_TOP_K


def test_filter_text_asset_class_and_category_variants():
    filt = build_metadata_filter(
        1001,
        asset_class="Furniture & Fixture",
        category="Vehicles",
    )
    clauses = filt["$and"]
    assert {"customerid": {"$eq": 1001}} in clauses
    class_clause = next(c["assetclass"]["$in"] for c in clauses if "assetclass" in c)
    cat_clause = next(c["category"]["$in"] for c in clauses if "category" in c)
    # Matches uppercase, title-case, trailing dot, and '&' <-> 'and'
    assert "Furniture & Fixture" in class_clause
    assert "FURNITURE & FIXTURE" in class_clause
    assert "Furniture and Fixture." in class_clause
    assert "Vehicles" in cat_clause
    assert "VEHICLES" in cat_clause
    assert "Vehicles." in cat_clause


def test_query_fallback_rescues_spacing_variants_and_blocks_other_asset_classes(monkeypatch):
    calls: list[dict] = []
    mixed = {
        "matches": [
            {
                "id": "wrong_class",
                "score": 0.96,
                "metadata": {
                    "customerid": 1001,
                    "assetclass": "VEHICLES",
                    "assetclassid": 1240,
                    "category": "VEHICLES",
                    "categoryid": 1010,
                    "subcategory": "CAR",
                    "makemodel": "MARUTI",
                },
            },
            {
                "id": "right_class",
                "score": 0.74,
                "metadata": {
                    "customerid": 1001,
                    "assetclass": "R & D OFFICE MACHINERY",
                    "assetclassid": 1241,
                    "category": "OFFICE MACHINERY",
                    "categoryid": 1030,
                    "subcategory": "Printer",
                    "makemodel": "HP",
                },
            },
        ]
    }

    class _Index:
        def query(self, **kwargs):
            calls.append(kwargs)
            filt = str(kwargs.get("filter") or {})
            # Primary text $in often misses odd spacing; later fallback/id queries return rows.
            if "assetclass" in filt and "$in" in filt and "1241" not in filt:
                return {"matches": []}
            return mixed

    monkeypatch.setattr(pinecone_service, "get_pinecone_index", lambda: _Index())
    monkeypatch.setattr(pinecone_service, "_hierarchy_cache", {})
    rows = query_masterdata(
        [0.1, 0.2],
        customer_id=1001,
        asset_class="R&D Office Machinery",
        request_id="fb",
    )
    assert len(calls) >= 2
    assert [r["_id"] for r in rows] == ["right_class"]
    assert rows[0]["assetclassid"] == 1241


def test_resolve_sibling_hierarchy_ids_merges_duplicate_vehicles_trees():
    tax = [
        {
            "assetclassid": 2024,
            "assetclass": "Vehicles",
            "categoryid": 1397,
            "category": "Vehicles.",
        },
        {
            "assetclassid": 1240,
            "assetclass": "VEHICLES",
            "categoryid": 1010,
            "category": "VEHICLES",
        },
        {
            "assetclassid": 1002,
            "assetclass": "Furniture & Fixture",
            "categoryid": 1001,
            "category": "Furniture",
        },
    ]
    class_ids, cat_ids, class_text, cat_text = resolve_sibling_hierarchy_ids(
        tax,
        asset_class_id=2024,
        asset_class="Vehicles",
        category_id=1397,
        category="Vehicles.",
    )
    assert class_ids == [1240, 2024]
    assert cat_ids == [1010, 1397]
    assert class_text == "Vehicles"
    assert cat_text == "Vehicles."


def test_row_matches_hierarchy_scope_ids_are_strict():
    row = {
        "customerid": 1001,
        "assetclassid": 1240,
        "assetclass": "VEHICLES",
        "categoryid": 1010,
        "category": "VEHICLES",
        "makemodel": "Ambulance",
        "makemodelid": 3016,
    }
    # Locked AssetClassId/CategoryId must not accept a different tree, even with same label.
    assert not row_matches_hierarchy_scope(
        row,
        customer_id=1001,
        asset_class_id=2024,
        asset_class="Vehicles",
        category_id=1397,
        category="Vehicles.",
    )
    # Text-only scope may accept label-equivalent rows / sibling id lists.
    assert row_matches_hierarchy_scope(
        row,
        customer_id=1001,
        asset_class="Vehicles",
        category="Vehicles.",
        asset_class_ids=[1240, 2024],
        category_ids=[1010, 1397],
    )
    assert not row_matches_hierarchy_scope(
        row,
        customer_id=1001,
        asset_class="Furniture & Fixture",
        asset_class_ids=[1002],
        category_ids=[1001],
    )


def test_query_locked_asset_class_id_does_not_cross_to_sibling_tree(monkeypatch):
    """When AssetClassId=2024 is locked, do not fetch Ambulance from VEHICLES/1240."""
    calls: list[dict] = []

    class _Index:
        def query(self, **kwargs):
            calls.append(kwargs)
            filt = str(kwargs.get("filter") or {})
            # Strict lock should only query 2024 / 1397 — never pull 1240 Ambulance.
            if "1240" in filt:
                return {
                    "matches": [
                        {
                            "id": "ambulance-3016",
                            "score": 0.99,
                            "metadata": {
                                "customerid": 1001,
                                "assetclassid": 1240,
                                "assetclass": "VEHICLES",
                                "categoryid": 1010,
                                "category": "VEHICLES",
                                "makemodelid": 3016,
                                "makemodel": "Ambulance",
                            },
                        }
                    ]
                }
            return {
                "matches": [
                    {
                        "id": "force-motor",
                        "score": 0.66,
                        "metadata": {
                            "customerid": 1001,
                            "assetclassid": 2024,
                            "assetclass": "Vehicles",
                            "categoryid": 1397,
                            "category": "Vehicles.",
                            "subcategory": "CRITICAL CARE AMBULANCE",
                            "makemodelid": 13956,
                            "makemodel": "FORCE MOTOR",
                        },
                    }
                ]
            }

    monkeypatch.setattr(pinecone_service, "get_pinecone_index", lambda: _Index())
    monkeypatch.setattr(pinecone_service, "_hierarchy_cache", {})
    rows = query_masterdata(
        [0.1, 0.2],
        customer_id=1001,
        asset_class_id=2024,
        asset_class="Vehicles",
        category_id=1397,
        category="Vehicles.",
        request_id="ambulance-locked",
    )
    assert rows
    assert all(r.get("assetclassid") == 2024 for r in rows)
    assert all(r.get("makemodelid") != 3016 for r in rows)
    assert not any("1240" in str(c.get("filter")) for c in calls)


def test_query_text_only_asset_class_expands_sibling_ids(monkeypatch):
    """Text-only AssetClass=Vehicles may search both Vehicles/2024 and VEHICLES/1240."""
    calls: list[dict] = []
    tax_matches = {
        "matches": [
            {
                "id": "tax-2024",
                "score": 0.1,
                "metadata": {
                    "customerid": 1001,
                    "assetclassid": 2024,
                    "assetclass": "Vehicles",
                    "categoryid": 1397,
                    "category": "Vehicles.",
                },
            },
            {
                "id": "tax-1240",
                "score": 0.1,
                "metadata": {
                    "customerid": 1001,
                    "assetclassid": 1240,
                    "assetclass": "VEHICLES",
                    "categoryid": 1010,
                    "category": "VEHICLES",
                },
            },
        ]
    }
    ambulance_matches = {
        "matches": [
            {
                "id": "ambulance-3016",
                "score": 0.82,
                "metadata": {
                    "customerid": 1001,
                    "assetclassid": 1240,
                    "assetclass": "VEHICLES",
                    "categoryid": 1010,
                    "category": "VEHICLES",
                    "subcategoryid": 2105,
                    "subcategory": "VEHICLE",
                    "makemodelid": 3016,
                    "makemodel": "Ambulance",
                    "model": "",
                },
            }
        ]
    }

    class _Index:
        def query(self, **kwargs):
            calls.append(kwargs)
            filt = str(kwargs.get("filter") or {})
            if "1240" in filt and "2024" in filt:
                return ambulance_matches
            return tax_matches

    monkeypatch.setattr(pinecone_service, "get_pinecone_index", lambda: _Index())
    monkeypatch.setattr(pinecone_service, "_hierarchy_cache", {})
    rows = query_masterdata(
        [0.1, 0.2],
        customer_id=1001,
        asset_class="Vehicles",
        request_id="ambulance-text-only",
    )
    assert rows
    assert rows[0]["makemodelid"] == 3016
    assert any("1240" in str(c.get("filter")) and "2024" in str(c.get("filter")) for c in calls)
