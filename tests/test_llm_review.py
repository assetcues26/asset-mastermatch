"""Tests for optional ENABLE_LLM_REVIEW / ENABLE_SUBCATEGORY_GENERATION paths."""

from __future__ import annotations

from asset_master_match.services.match_service import match_one_asset


def test_llm_review_off_ignores_select_payload(
    mock_embedding, mock_pinecone, mock_llm, sample_candidate, monkeypatch
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        False,
    )
    mock_embedding()
    low = {**sample_candidate, "makemodel": "Other", "makemodelid": 1, "score": 0.70}
    high = {
        **sample_candidate,
        "makemodel": "8 gb ram",
        "makemodelid": 10338,
        "score": 0.91,
    }
    mock_pinecone([low, high])
    # Would pick low if LLM ran; with flag OFF top-score wins.
    mock_llm({"candidate_index": 1, "make_model_generated": "N"})
    result = match_one_asset(
        {"AssetName": "hdd 16 gb ram"},
        customer_id=1004,
        request_id="llm-off",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["MakeModelId"] == 10338


def test_llm_review_picks_non_top_candidate(
    mock_embedding, mock_pinecone, monkeypatch, sample_candidate
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    low = {
        **sample_candidate,
        "makemodel": "Dining Table",
        "makemodelid": 2001,
        "score": 0.70,
    }
    high = {
        **sample_candidate,
        "makemodel": "Server Room Rack",
        "makemodelid": 3416,
        "score": 0.92,
    }
    mock_pinecone([high, low])

    def _llm(prompt, request_id=""):
        assert "Dining Table" in prompt
        assert "Server Room Rack" in prompt
        return {"candidate_index": 2, "make_model_generated": "N"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {
            "AssetName": "Dining Table 900x900x750",
            "AssetDescription": "Dining Table, White table top",
        },
        customer_id=1004,
        request_id="llm-pick",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["master"]["MakeModel"] == "Dining Table"
    assert result["master"]["MakeModelId"] == 2001
    assert result["SubCategoryGenerated"] == "N"


def test_llm_review_index_zero_wipes_and_generates_make_model(
    mock_embedding, mock_pinecone, monkeypatch, sample_candidate
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        False,
    )
    mock_embedding()
    mock_pinecone([sample_candidate])
    calls: list[str] = []

    def _llm(prompt, request_id=""):
        calls.append(prompt)
        if "candidate_index" in prompt and "Candidates" in prompt:
            return {"candidate_index": 0, "make_model_generated": "N"}
        return {"make_model": "Generic building works"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {"AssetName": "Building works"},
        customer_id=1158,
        request_id="llm-zero",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["MakeModel"] == "Generic building works"
    assert result["master"]["SubCategory"] is None
    assert result["master"]["CategoryId"] == 1039
    assert "No acceptable" in result["Message"]
    assert len(calls) == 2


def test_llm_review_fail_falls_back_to_top_score(
    mock_embedding, mock_pinecone, monkeypatch, sample_candidate
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    mock_pinecone([sample_candidate])

    def _llm(*_a, **_k):
        raise RuntimeError("gemini down")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {"AssetName": "hdd 16 gb ram"},
        customer_id=1004,
        request_id="llm-fail",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["master"]["MakeModel"] == "8 gb ram"
    assert result["master"]["MakeModelId"] == 10338
    assert result.get("Error") is not True


def test_llm_review_path_c_generates_when_make_model_na(
    mock_embedding, mock_pinecone, monkeypatch, sample_candidate
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    row = {**sample_candidate, "makemodel": "N/A", "makemodelid": 1756, "score": 0.85}
    mock_pinecone([row])
    calls: list[dict] = []

    def _llm(prompt, request_id=""):
        if "candidate_index" in prompt and "Candidates" in prompt:
            calls.append({"stage": "select"})
            return {"candidate_index": 1, "make_model_generated": "N"}
        calls.append({"stage": "generate"})
        return {"make_model": "Aluminium step ladder 6 ft"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {"AssetName": "Aluminium step ladder 6 ft"},
        customer_id=1004,
        request_id="llm-path-c",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "Y"
    assert result["master"]["MakeModel"] == "Aluminium step ladder 6 ft"
    assert result["master"]["MakeModelId"] is None
    assert result["master"]["CategoryId"] == 1039
    assert [c["stage"] for c in calls] == ["select", "generate"]


def test_wipe_generates_subcategory_when_enabled(mock_embedding, mock_pinecone, monkeypatch):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        False,
    )
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    mock_embedding()
    mock_pinecone([])
    calls: list[str] = []

    def _llm(prompt, request_id=""):
        calls.append(prompt)
        if "sub_category" in prompt:
            return {
                "make_model": "CWIP works",
                "sub_category": "Leasehold Improvement",
            }
        return {"make_model": "CWIP works"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    # Category is given so the SubCategory is allowed (QA #2: no Category -> no SubCategory).
    result = match_one_asset(
        {"AssetName": "General Contract Works", "Category": "Construction"},
        customer_id=1158,
        request_id="subcat-on",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["SubCategoryGenerated"] == "Y"
    assert result["master"]["MakeModel"] == "CWIP works"
    assert result["master"]["SubCategory"] == "Leasehold Improvement"
    assert result["master"]["SubCategoryId"] is None
    assert result["master"]["MakeModelId"] is None
    assert len(calls) == 1


def test_wipe_skips_subcategory_when_disabled(mock_embedding, mock_pinecone, mock_llm, monkeypatch):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        False,
    )
    mock_embedding()
    mock_pinecone([])
    mock_llm({"make_model": "Unknown device"})
    result = match_one_asset(
        {"AssetName": "unknown device"},
        customer_id=1004,
        request_id="subcat-off",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["SubCategory"] is None


def test_llm_review_generates_model_only_when_master_model_missing(
    mock_embedding, mock_pinecone, monkeypatch, sample_candidate
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    row = {
        **sample_candidate,
        "makemodel": "HP",
        "makemodelid": 2626,
        "model": None,
        "modelid": None,
        "score": 0.90,
    }
    mock_pinecone([row])
    stages: list[str] = []

    def _llm(prompt, request_id=""):
        if "candidate_index" in prompt and "Candidates" in prompt:
            stages.append("select")
            return {
                "candidate_index": 1,
                "make_model_generated": "N",
                "model_generated": "Y",
            }
        stages.append("model_only")
        assert "<existing_make_model>" in prompt
        return {"model": "HP EliteBook 840 G10"}  # leading HP must be stripped

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {"AssetName": "HP EliteBook 840 G10"},
        customer_id=1158,
        request_id="llm-model-null",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["ModelGenerated"] == "Y"
    assert result["master"]["MakeModel"] == "HP"
    assert result["master"]["MakeModelId"] == 2626
    assert result["master"]["Model"] == "EliteBook 840 G10"
    assert result["master"]["ModelId"] is None
    assert stages == ["model_only"]


def test_llm_review_generates_model_only_when_master_model_mismatches(
    mock_embedding, mock_pinecone, monkeypatch, sample_candidate
):
    """Even if LLM says model_generated=N, a mismatched catalog Model triggers replacement."""
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    row = {
        **sample_candidate,
        "makemodel": "Apple",
        "makemodelid": 101,
        "model": "MacBook Air M1",
        "modelid": 405,
        "score": 0.89,
    }
    mock_pinecone([row])
    stages: list[str] = []

    def _llm(prompt, request_id=""):
        if "candidate_index" in prompt and "Candidates" in prompt:
            stages.append("select")
            return {
                "candidate_index": 1,
                "make_model_generated": "N",
                "model_generated": "N",  # deterministic mismatch check still catches Air M1 vs Pro 16 M3
            }
        stages.append("model_only")
        return {"model": "MacBook Pro 16 M3"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {"AssetName": "Apple MacBook Pro 16 M3"},
        customer_id=1072,
        request_id="llm-model-mismatch",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["ModelGenerated"] == "Y"
    assert result["master"]["MakeModel"] == "Apple"
    assert result["master"]["MakeModelId"] == 101
    assert result["master"]["Model"] == "MacBook Pro 16 M3"
    assert result["master"]["ModelId"] is None
    assert stages == ["model_only"]


def test_clear_winner_skips_review_when_name_agrees(
    mock_embedding, mock_pinecone, monkeypatch, sample_candidate
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    weak = {
        **sample_candidate,
        "makemodel": "HP Pavilion",
        "makemodelid": 2,
        "model": "Pavilion",
        "score": 0.70,
    }
    strong = {
        **sample_candidate,
        "makemodel": "HP Victus",
        "makemodelid": 9,
        "model": "Victus",
        "score": 0.93,
    }
    mock_pinecone([strong, weak])

    def _llm(*_a, **_k):
        raise AssertionError("clear winner must not call Gemini")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {"AssetName": "HP Victus", "AssetClassId": 1107, "GenerationConfig": "Y"},
        customer_id=1004,
        request_id="clear-winner",
    )
    assert result["MatchFound"] == "Y"
    assert result["master"]["MakeModel"] == "HP Victus"
    assert result["master"]["MakeModelId"] == 9


def test_close_scores_still_ask_review(
    mock_embedding, mock_pinecone, monkeypatch, sample_candidate
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    first = {**sample_candidate, "makemodel": "HP Victus", "makemodelid": 9, "score": 0.80}
    second = {**sample_candidate, "makemodel": "HP Pavilion", "makemodelid": 2, "score": 0.76}
    mock_pinecone([first, second])
    called = {"review": False}

    def _llm(prompt, request_id=""):
        del request_id
        if "candidate_index" in prompt:
            called["review"] = True
            return {"candidate_index": 2, "make_model_generated": "N"}
        return {"make_model": "unused"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {"AssetName": "HP Pavilion 15", "AssetClassId": 1107, "GenerationConfig": "Y"},
        customer_id=1004,
        request_id="close-scores",
    )
    assert called["review"] is True
    assert result["master"]["MakeModelId"] == 2


def test_wipe_reuses_existing_subcategory(mock_embedding, mock_pinecone, monkeypatch):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    mock_embedding()
    mock_pinecone(
        [
            {
                "customerid": 1004,
                "assetclassid": 1002,
                "assetclass": "Furniture",
                "categoryid": 7,
                "category": "Furniture",
                "subcategory": "Fan",
                "subcategoryid": 1,
                "makemodel": "Other fan",
                "makemodelid": 11,
                "score": 0.42,
            },
            {
                "customerid": 1004,
                "assetclassid": 1002,
                "assetclass": "Furniture",
                "categoryid": 7,
                "category": "Furniture",
                "subcategory": "Pedestal Fan",
                "subcategoryid": 2,
                "makemodel": "Other pedestal",
                "makemodelid": 12,
                "score": 0.40,
            },
        ]
    )

    def _llm(prompt, request_id=""):
        del request_id
        assert "Pedestal Fan" in prompt
        assert "sub_category" in prompt
        return {
            "make_model": "Usha",
            "model": None,
            "sub_category": "Brand New Fan Type",
        }

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {
            "AssetName": "Usha Pedestal Fan",
            "AssetClassId": 1002,
            "AssetClass": "Furniture",
            "Category": "Furniture",
            "CategoryId": 7,
            "GenerationConfig": "Y",
        },
        customer_id=1004,
        request_id="reuse-sub",
    )
    assert result["MatchFound"] == "N"
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["SubCategory"] == "Pedestal Fan"
    assert result["master"]["SubCategoryId"] == 2
    assert result["master"]["MakeModel"] == "Usha"
    assert result["master"]["MakeModelId"] is None


def test_model_can_reuse_a_similar_subcategory(mock_embedding, mock_pinecone, monkeypatch):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    mock_embedding()
    from asset_master_match.services.match_service import _wipe_hierarchy_cache

    _wipe_hierarchy_cache.clear()
    mock_pinecone(
        [
            {
                "customerid": 1004,
                "assetclassid": 1201,
                "assetclass": "IT Assets",
                "categoryid": 1667,
                "category": "Office Equipment",
                "subcategory": "Notebook",
                "subcategoryid": 50,
                "makemodel": "Other notebook",
                "makemodelid": 80,
                "score": 0.41,
            }
        ]
    )

    def _llm(prompt, request_id=""):
        del request_id
        listed = prompt.split("<existing_subcategories>", 1)[1].split("</existing_subcategories>", 1)[0]
        assert "Notebook" in listed
        return {"make_model": "Dell", "model": "Latitude", "sub_category": "Notebook"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {
            "AssetName": "Dell Latitude Laptop",
            "AssetClassId": 1201,
            "AssetClass": "IT Assets",
            "Category": "Data Processing Equipments",
            "CategoryId": 1667,
            "GenerationConfig": "Y",
        },
        customer_id=1004,
        request_id="reuse-similar",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["MakeModel"] == "Dell"
    assert result["master"]["Model"] == "Latitude"
    assert result["master"]["MakeModelId"] is None
    assert result["master"]["SubCategory"] == "Notebook"
    assert result["master"]["SubCategoryId"] == 50


def test_switch_synonym_keeps_the_stored_subcategory(mock_embedding, mock_pinecone, monkeypatch):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    mock_embedding()
    from asset_master_match.services.match_service import _wipe_hierarchy_cache

    _wipe_hierarchy_cache.clear()
    mock_pinecone(
        [
            {
                "customerid": 1004,
                "assetclassid": 1201,
                "assetclass": "IT Assets",
                "categoryid": 1667,
                "category": "Office Equipment",
                "subcategory": "Switch",
                "subcategoryid": 9680,
                "makemodel": "D-Link",
                "makemodelid": 26307,
                "score": 0.42,
            }
        ]
    )

    def _llm(prompt, request_id=""):
        del request_id
        listed = prompt.split("<existing_subcategories>", 1)[1].split("</existing_subcategories>", 1)[0]
        assert "Switch" in listed
        return {"make_model": "S-Link", "model": None, "sub_category": "Network Switch"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {
            "AssetName": "S-Link Switch",
            "AssetClassId": 1201,
            "AssetClass": "IT Assets",
            "Category": "Data Processing Equipments",
            "CategoryId": 1667,
            "GenerationConfig": "Y",
        },
        customer_id=1004,
        request_id="reuse-switch",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["MakeModel"] == "S-Link"
    assert result["master"]["MakeModelId"] is None
    assert result["master"]["SubCategory"] == "Switch"
    assert result["master"]["SubCategoryId"] == 9680


def test_caller_subcategory_is_kept_when_a_new_master_is_created(
    mock_embedding, mock_pinecone, monkeypatch
):
    """Mercusys sent as Switch 9680 must not come back as a generated Network Switch."""
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    mock_embedding()
    mock_pinecone([])

    def _llm(prompt, request_id=""):
        del prompt, request_id
        return {"make_model": "Mercusys", "model": None, "sub_category": "Network Switch"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        {
            "AssetName": "Mercusys Switch",
            "AssetClass": "Office Equipment",
            "AssetClassId": 1667,
            "Category": "IT Assets",
            "CategoryId": 1201,
            "SubCategory": "Switch",
            "SubCategoryId": 9680,
            "GenerationConfig": "Y",
        },
        customer_id=990102,
        request_id="caller-sub-lock",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["SubCategoryGenerated"] == "N"
    master = result["master"]
    assert master["AssetClass"] == "Office Equipment"
    assert master["AssetClassId"] == 1667
    assert master["Category"] == "IT Assets"
    assert master["CategoryId"] == 1201
    assert master["SubCategory"] == "Switch"
    assert master["SubCategoryId"] == 9680
    assert master["MakeModel"] == "Mercusys"
    assert master["MakeModelId"] is None


def test_caller_subcategory_beats_a_different_catalog_label(
    mock_embedding, mock_pinecone, monkeypatch
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        False,
    )
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    mock_embedding()
    mock_pinecone(
        [
            {
                "customerid": 990102,
                "assetclassid": 1667,
                "assetclass": "Office Equipment",
                "categoryid": 1201,
                "category": "IT Assets",
                "subcategory": "Network Switch",
                "subcategoryid": 111,
                "makemodel": "Other switch",
                "makemodelid": 50,
                "score": 0.42,
            }
        ]
    )
    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        lambda *_a, **_k: {
            "make_model": "Mercusys",
            "model": None,
            "sub_category": "Network Switch",
        },
    )
    result = match_one_asset(
        {
            "AssetName": "Mercusys Switch",
            "AssetClass": "Office Equipment",
            "AssetClassId": 1667,
            "Category": "IT Assets",
            "CategoryId": 1201,
            "SubCategory": "Switch",
            "SubCategoryId": 9680,
            "GenerationConfig": "Y",
        },
        customer_id=990102,
        request_id="caller-sub-over-catalog",
    )
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["SubCategory"] == "Switch"
    assert result["master"]["SubCategoryId"] == 9680
    assert result["master"]["MakeModel"] == "Mercusys"


def test_saved_suggestion_cannot_replace_the_caller_subcategory(
    mock_embedding, mock_pinecone, monkeypatch
):
    from asset_master_match.services.pending_suggestions import MemoryPendingStore

    store = MemoryPendingStore()
    monkeypatch.setattr(
        "asset_master_match.services.match_service.get_pending_store",
        lambda: store,
    )
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    mock_embedding()
    mock_pinecone([])
    calls = {"n": 0}

    def _llm(prompt, request_id=""):
        del prompt, request_id
        calls["n"] += 1
        return {"make_model": "Mercusys", "model": None, "sub_category": "Network Switch"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    asset = {
        "AssetName": "Mercusys Switch",
        "AssetClass": "Office Equipment",
        "AssetClassId": 1667,
        "Category": "IT Assets",
        "CategoryId": 1201,
        "GenerationConfig": "Y",
    }
    first = match_one_asset(asset, customer_id=990102, request_id="saved-sub-a")
    second = match_one_asset(
        {**asset, "SubCategory": "Switch", "SubCategoryId": 9680},
        customer_id=990102,
        request_id="saved-sub-b",
    )
    assert first["SubCategoryGenerated"] == "Y"
    assert first["master"]["SubCategory"] == "Network Switch"
    assert first["master"]["SubCategoryId"] is None
    assert calls["n"] == 1
    assert second["MakeModelGenerated"] == "Y"
    assert second["SubCategoryGenerated"] == "N"
    assert second["master"]["MakeModel"] == "Mercusys"
    assert second["master"]["SubCategory"] == "Switch"
    assert second["master"]["SubCategoryId"] == 9680
    assert calls["n"] == 1


def test_caller_subcategory_kept_when_subcategory_generation_is_off(
    mock_embedding, mock_pinecone, mock_llm, monkeypatch
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        False,
    )
    mock_embedding()
    mock_pinecone([])
    mock_llm({"make_model": "Mercusys", "model": None, "sub_category": "Network Switch"})
    result = match_one_asset(
        {
            "AssetName": "Mercusys MS108G",
            "AssetClass": "Office Equipment",
            "AssetClassId": 1667,
            "Category": "IT Assets",
            "CategoryId": 1201,
            "SubCategory": "Switch",
            "SubCategoryId": 9680,
            "GenerationConfig": "Y",
        },
        customer_id=990102,
        request_id="caller-sub-flag-off",
    )
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["SubCategory"] == "Switch"
    assert result["master"]["SubCategoryId"] == 9680
    assert result["master"]["MakeModel"] == "Mercusys"


def test_hierarchy_discover_keeps_each_subcategory(monkeypatch):
    from asset_master_match.services.match_service import (
        _discover_scoped_hierarchy_rows,
        _wipe_hierarchy_cache,
    )

    rows = [
        {
            "assetclassid": 1201,
            "assetclass": "IT Assets",
            "categoryid": 1667,
            "category": "Office Equipment",
            "subcategory": "Printer",
            "subcategoryid": 1,
        },
        {
            "assetclassid": 1201,
            "assetclass": "IT Assets",
            "categoryid": 1667,
            "category": "Office Equipment",
            "subcategory": "Switch",
            "subcategoryid": 9680,
        },
    ]
    monkeypatch.setattr(
        "asset_master_match.services.match_service._scoped_query_masterdata",
        lambda *_args, **_kwargs: rows,
    )
    _wipe_hierarchy_cache.clear()
    found = _discover_scoped_hierarchy_rows(
        [0.1],
        customer_id=990199,
        asset_class_id=1201,
        category_id=1667,
    )
    assert {row["subcategory"] for row in found} == {"Printer", "Switch"}


def _dell_row(**overrides):
    row = {
        "_id": "dell-laptop",
        "customerid": 1026,
        "assetclass": "Office Equipment",
        "assetclassid": 1667,
        "category": "IT Assets",
        "categoryid": 1201,
        "subcategory": "Laptop",
        "subcategoryid": 9655,
        "makemodel": "DELL",
        "makemodelid": 13847,
        "model": "",
        "score": 0.55,
    }
    row.update(overrides)
    return row


def _it_asset(**overrides):
    asset = {
        "AssetName": "DELL",
        "AssetClass": "Office Equipment",
        "AssetClassId": 1667,
        "Category": "IT Assets",
        "CategoryId": 1201,
        "GenerationConfig": "Y",
    }
    asset.update(overrides)
    return asset


def test_exact_make_wins_when_review_would_reject_it(
    mock_embedding, mock_pinecone, monkeypatch
):
    """DELL is stored under Laptop. The name does not say laptop, so review must not create another Dell."""
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    nearer = _dell_row(
        _id="precision",
        makemodel="Precision 3650",
        makemodelid=18506,
        subcategory="Desktop",
        subcategoryid=9654,
        score=0.93,
    )
    mock_pinecone([nearer, _dell_row()])

    def _llm(*_a, **_k):
        raise AssertionError("exact catalog make must not ask the review model")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(_it_asset(), customer_id=1026, request_id="exact-dell")
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["ModelGenerated"] == "N"
    assert result["SubCategoryGenerated"] == "N"
    assert result["Message"] is None
    assert result["master"]["MakeModel"] == "DELL"
    assert result["master"]["MakeModelId"] == 13847
    assert result["master"]["SubCategory"] == "Laptop"
    assert result["master"]["SubCategoryId"] == 9655
    assert "AuditIndicator" not in result["master"]


def test_exact_make_is_case_insensitive(mock_embedding, mock_pinecone, monkeypatch):
    mock_embedding()
    mock_pinecone([_dell_row(makemodel="DELL")])

    def _llm(*_a, **_k):
        raise AssertionError("exact catalog make must not ask the review model")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        _it_asset(AssetName="dell"),
        customer_id=1026,
        request_id="exact-case",
    )
    assert result["master"]["MakeModelId"] == 13847
    assert result["MakeModelGenerated"] == "N"


def test_higher_score_exact_make_wins_when_two_subcategories(
    mock_embedding, mock_pinecone, monkeypatch
):
    mock_embedding()
    laptop = _dell_row(score=0.70, makemodelid=13847)
    desktop = _dell_row(
        _id="dell-desktop",
        subcategory="Desktop",
        subcategoryid=9654,
        makemodelid=99,
        score=0.91,
    )
    mock_pinecone([laptop, desktop])

    def _llm(*_a, **_k):
        raise AssertionError("exact catalog make must not ask the review model")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(_it_asset(), customer_id=1026, request_id="exact-two")
    assert result["master"]["MakeModelId"] == 99
    assert result["master"]["SubCategory"] == "Desktop"


def test_tied_exact_makes_use_lowest_id(mock_embedding, mock_pinecone, monkeypatch):
    mock_embedding()
    laptop = _dell_row(score=0.80, makemodelid=13847)
    desktop = _dell_row(
        _id="dell-desktop",
        subcategory="Desktop",
        subcategoryid=9654,
        makemodelid=20,
        score=0.80,
    )
    mock_pinecone([desktop, laptop])

    def _llm(*_a, **_k):
        raise AssertionError("exact catalog make must not ask the review model")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(_it_asset(), customer_id=1026, request_id="exact-tie")
    assert result["master"]["MakeModelId"] == 20


def test_exact_make_in_another_subcategory_stays_a_miss(
    mock_embedding, mock_pinecone, monkeypatch
):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    mock_pinecone([_dell_row()])
    result = match_one_asset(
        _it_asset(SubCategory="Switch", SubCategoryId=9680, GenerationConfig="N"),
        customer_id=1026,
        request_id="exact-wrong-sub",
    )
    assert result["MatchFound"] == "N"
    assert result["master"] is None
    assert result["MakeModelGenerated"] == "N"
    assert result["Message"] is None


def test_exact_make_found_on_wider_scan_after_review_rejects(
    mock_embedding, monkeypatch
):
    """The first page can miss DELL. Review may say none. The wider read still returns the catalog row."""
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    other = _dell_row(
        _id="acer",
        makemodel="Acer",
        makemodelid=9545,
        subcategory="Desktop",
        subcategoryid=9654,
        score=0.9,
    )
    dell = _dell_row(score=0.61)

    def _query(*_a, **kwargs):
        if kwargs.get("top_k") == 500:
            return [dell]
        return [other]

    monkeypatch.setattr(
        "asset_master_match.services.match_service.query_masterdata",
        _query,
    )
    calls = {"review": 0, "wipe": 0}

    def _llm(prompt, request_id=""):
        del request_id
        if "candidate_index" in prompt and "Candidates" in prompt:
            calls["review"] += 1
            return {"candidate_index": 0, "make_model_generated": "N", "model_generated": "N"}
        calls["wipe"] += 1
        return {"make_model": "Dell", "sub_category": "Desktop"}

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        _it_asset(GenerationConfig="Yes"),
        customer_id=1026,
        request_id="exact-wide",
    )
    assert calls == {"review": 1, "wipe": 0}
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["master"]["MakeModelId"] == 13847
    assert result["master"]["SubCategory"] == "Laptop"
    assert result["Message"] is None


def test_generation_off_still_returns_exact_make_from_wider_scan(
    mock_embedding, monkeypatch
):
    mock_embedding()
    other = _dell_row(
        _id="acer",
        makemodel="Acer",
        makemodelid=9545,
        score=0.9,
    )

    def _query(*_a, **kwargs):
        if kwargs.get("top_k") == 500:
            return [_dell_row()]
        return [other]

    monkeypatch.setattr(
        "asset_master_match.services.match_service.query_masterdata",
        _query,
    )

    def _llm(prompt, request_id=""):
        del request_id
        if "candidate_index" in prompt:
            return {"candidate_index": 0, "make_model_generated": "N"}
        raise AssertionError("generation is off")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    result = match_one_asset(
        _it_asset(GenerationConfig="N"),
        customer_id=1026,
        request_id="exact-wide-n",
    )
    assert result["MatchFound"] == "Y"
    assert result["master"]["MakeModelId"] == 13847
    assert result["MakeModelGenerated"] == "N"


def test_different_make_is_not_an_exact_hit(mock_embedding, mock_pinecone, monkeypatch):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_LLM_REVIEW",
        True,
    )
    mock_embedding()
    mock_pinecone(
        [
            _dell_row(
                _id="dlink",
                makemodel="D-Link",
                makemodelid=26307,
                subcategory="Switch",
                subcategoryid=9680,
                score=0.88,
            )
        ]
    )

    def _llm(prompt, request_id=""):
        del request_id
        if "candidate_index" in prompt:
            return {"candidate_index": 0, "make_model_generated": "N"}
        raise AssertionError("generation is off")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _llm,
    )
    result = match_one_asset(
        _it_asset(AssetName="Mercusys", GenerationConfig="N"),
        customer_id=1026,
        request_id="not-exact",
    )
    assert result["MatchFound"] == "N"
    assert result["master"] is None
    assert result["MakeModelGenerated"] == "N"
