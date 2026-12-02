"""Pinecone metadata filter rules."""

from asset_master_match.services import pinecone_service
from asset_master_match.services.pinecone_service import build_metadata_filter, query_masterdata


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

    class _Index:
        def query(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                # Primary $in missed "R & D OFFICE MACHINERY" when caller sent "R&D Office Machinery"
                return {"matches": []}
            return {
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

    monkeypatch.setattr(pinecone_service, "get_pinecone_index", lambda: _Index())
    rows = query_masterdata(
        [0.1, 0.2],
        customer_id=1001,
        asset_class="R&D Office Machinery",
        request_id="fb",
    )
    assert len(calls) == 2
    assert [r["_id"] for r in rows] == ["right_class"]
    assert rows[0]["assetclassid"] == 1241
