"""HTTP + orchestration tests with Gemini/Pinecone mocked."""

from __future__ import annotations

import json
import time

from asset_master_match.core.config import MAX_ASSET_NAME_LENGTH
from asset_master_match.services import match_service
from asset_master_match.services.match_service import (
    MSG_TIMED_OUT,
    match_one_asset,
    run_asset_master_match,
)


def _body(resp) -> dict:
    return json.loads(resp.get_body().decode("utf-8"))


def test_http_rejects_missing_customer(make_http_request):
    resp = run_asset_master_match(make_http_request({"assets": [{"AssetName": "x"}]}))
    assert resp.status_code == 400
    assert "CustomerId" in _body(resp)["error"]


def test_http_rejects_empty_assets(make_http_request):
    resp = run_asset_master_match(make_http_request({"CustomerId": 1004, "assets": []}))
    assert resp.status_code == 400


def test_http_rejects_too_many_assets(make_http_request, monkeypatch):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.MAX_ASSETS_PER_REQUEST",
        2,
    )
    resp = run_asset_master_match(
        make_http_request(
            {
                "CustomerId": 1004,
                "assets": [
                    {"AssetName": "a"},
                    {"AssetName": "b"},
                    {"AssetName": "c"},
                ],
            }
        )
    )
    assert resp.status_code == 400
    assert "At most" in _body(resp)["error"]


def test_http_rejects_non_dict_asset(make_http_request):
    resp = run_asset_master_match(
        make_http_request(
            {
                "CustomerId": 1004,
                "assets": [
                    {"AssetName": "ok"},
                    "not-an-object",
                ],
            }
        )
    )
    assert resp.status_code == 400
    assert "assets[1] must be an object" in _body(resp)["error"]


def test_http_rejects_requests_missing_customer(make_http_request):
    resp = run_asset_master_match(
        make_http_request({"requests": [{"assets": [{"AssetName": "x"}]}]})
    )
    assert resp.status_code == 400
    assert "CustomerId" in _body(resp)["error"]


def test_http_rejects_too_many_assets_across_customers(make_http_request, monkeypatch):
    monkeypatch.setattr(
        "asset_master_match.services.match_service.MAX_ASSETS_PER_REQUEST",
        3,
    )
    resp = run_asset_master_match(
        make_http_request(
            {
                "requests": [
                    {
                        "CustomerId": 1001,
                        "assets": [{"AssetName": "a"}, {"AssetName": "b"}],
                    },
                    {
                        "CustomerId": 1004,
                        "assets": [{"AssetName": "c"}, {"AssetName": "d"}],
                    },
                ]
            }
        )
    )
    assert resp.status_code == 400
    assert "At most" in _body(resp)["error"]


def test_http_rejects_invalid_json(make_http_request):
    resp = run_asset_master_match(make_http_request(raw="{not-json"))
    assert resp.status_code == 400


def test_match_one_missing_asset_name():
    result = match_one_asset({}, customer_id=1004, request_id="t1")
    assert result["MatchFound"] == "N"
    assert result.get("Error") is True
    assert "AssetName" in result["Message"]


def test_match_one_asset_name_too_long():
    result = match_one_asset(
        {"AssetName": "x" * (MAX_ASSET_NAME_LENGTH + 1)},
        customer_id=1004,
        request_id="t1b",
    )
    assert result["MatchFound"] == "N"
    assert result.get("Error") is True
    assert "maximum length" in result["Message"]


def test_match_one_no_pinecone_hits(mock_embedding, mock_pinecone, mock_llm):
    mock_embedding()
    mock_pinecone([])
    mock_llm({"make_model": "Unknown device"})
    result = match_one_asset(
        {"AssetName": "unknown device"},
        customer_id=1004,
        request_id="t2",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["master"]["MakeModel"] == "Unknown device"
    assert result["master"]["MakeModelId"] is None
    assert result["master"]["AssetClassId"] == 1107
    assert "No master data" in result["Message"]


def test_wipe_echoes_input_asset_class_and_category(mock_embedding, mock_pinecone, mock_llm):
    """Wipe path copies caller's AssetClass/Category into master (text and/or ids)."""
    mock_embedding()
    mock_pinecone([])
    mock_llm({"make_model": "Building works"})
    result = match_one_asset(
        {
            "AssetName": "Building works",
            "AssetClass": "Leasehold Improvement",
            "AssetClassId": 1040,
            "Category": "Land and Building",
            "CategoryId": 1005,
        },
        customer_id=1158,
        request_id="wipe-echo",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["master"]["MakeModel"] == "Building works"
    assert result["master"]["MakeModelId"] is None
    assert result["master"]["AssetClass"] == "Leasehold Improvement"
    assert result["master"]["AssetClassId"] == 1040
    assert result["master"]["Category"] == "Land and Building"
    assert result["master"]["CategoryId"] == 1005
    assert result["master"]["SubCategoryId"] is None
    assert result["master"]["Model"] is None
    assert result["master"]["ModelId"] is None


def test_match_one_success_no_llm_reason(mock_embedding, mock_pinecone, mock_llm, sample_candidate):
    mock_embedding()
    mock_pinecone([sample_candidate])
    mock_llm(
        {
            "candidate_index": 1,
            "make_model": "16 gb ram",
            "make_model_generated": "Y",
            "reason": "capacity from name",  # ignored if model still sends it
        }
    )
    result = match_one_asset(
        {
            "AssetName": "hdd 16 gb ram",
            "CategoryId": 1039,
            "AssetClassId": 1107,
            "Cost": 50000,
        },
        customer_id=1004,
        request_id="t3",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["CustomerId"] == 1004
    assert result["Cost"] == 50000
    assert result["master"]["MakeModel"] == "8 gb ram"
    assert result["master"]["MakeModelId"] == 10338
    assert result["master"]["Model"] is None
    assert result["master"]["ModelId"] is None
    assert result["master"]["CategoryId"] == 1039
    assert result["Message"] is None


def test_match_one_returns_model_fields(mock_embedding, mock_pinecone, sample_candidate):
    mock_embedding()
    mock_pinecone(
        [
            {
                **sample_candidate,
                "_id": "1151",
                "makemodel": "Asus",
                "makemodelid": 98655,
                "model": "test1",
                "modelid": 1151,
                "assetclass": "TEBFGS",
                "assetclassid": 4947,
                "category": "IT_ASSET.",
                "categoryid": 1007,
                "subcategory": "Laptop",
                "subcategoryid": 1024,
            }
        ]
    )
    result = match_one_asset(
        {"AssetName": "Asus test1 laptop", "AssetClassId": 4947},
        customer_id=1001,
        request_id="model-1",
    )
    assert result["MatchFound"] == "Y"
    assert result["master"]["MakeModel"] == "Asus"
    assert result["master"]["MakeModelId"] == 98655
    assert result["master"]["Model"] == "test1"
    assert result["master"]["ModelId"] == 1151
    assert result["master"]["SubCategory"] == "Laptop"
    assert result["master"]["SubCategoryId"] == 1024


def test_match_one_embeds_name_plus_description(
    mock_pinecone, mock_llm, sample_candidate, monkeypatch
):
    seen: list[str] = []

    def _embed(text, request_id=""):
        seen.append(text)
        return [0.1] * 8

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_embedding",
        _embed,
    )
    mock_pinecone([sample_candidate])
    mock_llm(
        {
            "candidate_index": 1,
            "make_model": "8 gb ram",
            "make_model_generated": "N",
        }
    )
    result = match_one_asset(
        {
            "AssetName": "hdd 16 gb ram",
            "AssetDescription": "DDR4 module for rack server",
            "Cost": 100,
        },
        customer_id=1004,
        request_id="t3desc",
    )
    assert result["MatchFound"] == "Y"
    assert result["AssetDescription"] == "DDR4 module for rack server"
    # A strong name hit does not also embed the description.
    assert seen == ["hdd 16 gb ram"]


def test_match_one_embeds_description_when_name_hit_is_weak(
    mock_pinecone, mock_llm, sample_candidate, monkeypatch
):
    seen: list[str] = []

    def _embed(text, request_id=""):
        seen.append(text)
        return [0.1] * 8

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_embedding",
        _embed,
    )
    mock_pinecone([{**sample_candidate, "score": 0.66}])
    mock_llm(
        {
            "candidate_index": 1,
            "make_model": "8 gb ram",
            "make_model_generated": "N",
        }
    )
    result = match_one_asset(
        {
            "AssetName": "IIAT - 1200x650x700-1100ht",
            "AssetDescription": "LINEAR WORKSTATION",
        },
        customer_id=1158,
        request_id="t3weakdesc",
    )
    assert result["MatchFound"] == "Y"
    assert seen == [
        "IIAT - 1200x650x700-1100ht",
        "IIAT - 1200x650x700-1100ht\nLINEAR WORKSTATION",
    ]


def test_match_one_without_description_embeds_name_only(
    mock_pinecone, mock_llm, sample_candidate, monkeypatch
):
    seen: list[str] = []

    def _embed(text, request_id=""):
        seen.append(text)
        return [0.1] * 8

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_embedding",
        _embed,
    )
    mock_pinecone([sample_candidate])
    mock_llm(
        {
            "candidate_index": 1,
            "make_model": "8 gb ram",
            "make_model_generated": "N",
        }
    )
    result = match_one_asset(
        {"AssetName": "hdd 16 gb ram"},
        customer_id=1004,
        request_id="t3nodesc",
    )
    assert result["MatchFound"] == "Y"
    assert "AssetDescription" not in result
    assert seen == ["hdd 16 gb ram"]


def test_match_one_select_error_hides_exception(mock_embedding, mock_pinecone, monkeypatch):
    mock_embedding()
    mock_pinecone([{"customerid": 1004, "assetclassid": 1107, "makemodel": "N/A", "score": 0.8}])

    def _boom(*_a, **_k):
        raise RuntimeError("GEMINI_API_KEY environment variable not set.")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _boom,
    )
    result = match_one_asset(
        {"AssetName": "pump"},
        customer_id=1004,
        request_id="t4",
    )
    assert result["MatchFound"] == "N"
    assert result.get("Error") is True
    assert result["Message"] == "Failed to select master match"
    assert "GEMINI_API_KEY" not in result["Message"]
    assert "ErrorCode" not in result


def test_match_one_embed_unavailable(monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand.")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_embedding",
        _boom,
    )
    result = match_one_asset(
        {"AssetName": "pump"},
        customer_id=1004,
        request_id="t4b",
    )
    assert result["MatchFound"] == "N"
    assert result.get("Error") is True
    assert result["Message"] == "Embedding service unavailable"
    assert "503" not in result["Message"]


def test_match_one_select_unavailable(mock_embedding, mock_pinecone, monkeypatch):
    mock_embedding()
    mock_pinecone([{"customerid": 1004, "assetclassid": 1107, "makemodel": "N/A", "score": 0.8}])

    def _boom(*_a, **_k):
        raise RuntimeError("503 UNAVAILABLE high demand")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _boom,
    )
    result = match_one_asset(
        {"AssetName": "pump"},
        customer_id=1004,
        request_id="t4c",
    )
    assert result["Message"] == "Gemini selection unavailable"


def test_match_one_select_rate_limited(mock_embedding, mock_pinecone, monkeypatch):
    mock_embedding()
    mock_pinecone([{"customerid": 1004, "assetclassid": 1107, "makemodel": "NA", "score": 0.8}])

    def _boom(*_a, **_k):
        raise RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.generate_json",
        _boom,
    )
    result = match_one_asset(
        {"AssetName": "pump"},
        customer_id=1004,
        request_id="t4d",
    )
    assert result["Message"] == "Gemini rate limit hit"


def test_match_one_pinecone_unavailable(mock_embedding, monkeypatch):
    mock_embedding()

    def _boom(*_a, **_k):
        raise ValueError("PINECONE_API_KEY environment variable not set")

    monkeypatch.setattr(
        "asset_master_match.services.match_service.query_masterdata",
        _boom,
    )
    result = match_one_asset(
        {"AssetName": "pump"},
        customer_id=1004,
        request_id="t4e",
    )
    assert result["Message"] == "Master data search unavailable"
    assert "PINECONE_API_KEY" not in result["Message"]


def test_match_one_rejects_weak_score(mock_embedding, mock_pinecone, mock_llm, sample_candidate):
    mock_embedding()
    mock_pinecone([{**sample_candidate, "score": 0.58}])
    mock_llm({"make_model": "Project Salary"})
    result = match_one_asset(
        {"AssetName": "Project Salary"},
        customer_id=1158,
        request_id="weak",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["master"]["MakeModel"] == "Project Salary"
    assert result["master"]["MakeModelId"] is None
    assert result["master"]["CategoryId"] == 1039
    assert result["Message"] == "No acceptable master match"


def test_match_one_fallback_index_message(
    mock_embedding, mock_pinecone, mock_llm, sample_candidate
):
    mock_embedding()
    mock_pinecone([sample_candidate])
    mock_llm(
        {
            "candidate_index": 99,
            "make_model": "ignored",
            "make_model_generated": "Y",
        }
    )
    result = match_one_asset(
        {"AssetName": "hdd 8 gb ram"},
        customer_id=1004,
        request_id="t5",
    )
    assert result["MatchFound"] == "Y"
    assert result["Message"] is None
    assert result["master"]["MakeModel"] == "8 gb ram"
    assert result["master"]["MakeModelId"] == 10338
    assert result["MakeModelGenerated"] == "N"


def test_match_one_generates_when_stored_make_model_is_na(
    mock_embedding, mock_pinecone, mock_llm, sample_candidate
):
    mock_embedding()
    row = {**sample_candidate, "makemodel": "N/A", "makemodelid": 1756, "score": 0.82}
    mock_pinecone([row])
    mock_llm({"make_model": "Aluminium step ladder 6 ft"})
    result = match_one_asset(
        {"AssetName": "Aluminium step ladder 6 ft"},
        customer_id=1158,
        request_id="na",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "Y"
    assert result["master"]["MakeModel"] == "Aluminium step ladder 6 ft"
    assert result["master"]["MakeModelId"] is None
    assert result["master"]["CategoryId"] == 1039
    assert result["master"]["SubCategoryId"] == 10067


def test_match_one_master_follows_top_score(
    mock_embedding, mock_pinecone, sample_candidate, monkeypatch
):
    mock_embedding()
    low = {**sample_candidate, "makemodel": "Other model", "makemodelid": 2, "score": 0.70}
    high = {
        **sample_candidate,
        "makemodel": "Linear Workstation Small",
        "makemodelid": 1003,
        "model": "1200x650",
        "modelid": 501,
        "score": 0.91,
    }
    mock_pinecone([low, high])

    def _boom(*_a, **_k):
        raise AssertionError("llm should not run when MakeModel and Model both match master")

    monkeypatch.setattr("asset_master_match.services.match_service.generate_json", _boom)
    result = match_one_asset(
        {"AssetName": "Fixed LINEAR WORKSTATION - 1200x650"},
        customer_id=1158,
        request_id="stable",
    )
    assert result["MakeModelGenerated"] == "N"
    assert result["ModelGenerated"] == "N"
    assert result["master"]["MakeModel"] == "Linear Workstation Small"
    assert result["master"]["MakeModelId"] == 1003
    assert result["master"]["Model"] == "1200x650"
    assert result["master"]["ModelId"] == 501


def test_batch_partial_failure(
    make_http_request, mock_embedding, mock_pinecone, mock_llm, sample_candidate
):
    mock_embedding()
    mock_pinecone([sample_candidate])
    mock_llm(
        {
            "candidate_index": 1,
            "make_model": "8 gb ram",
            "make_model_generated": "N",
        }
    )
    resp = run_asset_master_match(
        make_http_request(
            {
                "CustomerId": 1004,
                "assets": [
                    {"AssetName": "hdd 8 gb ram", "Count": 1},
                    {"AssetType": "PP&E", "Count": 1},  # missing AssetName
                ],
            }
        )
    )
    assert resp.status_code == 200
    body = _body(resp)
    assert "CustomerId" not in body
    assert len(body["results"]) == 2
    assert body["results"][0]["CustomerId"] == 1004
    assert body["results"][0]["MatchFound"] == "Y"
    assert body["results"][0]["Message"] is None
    assert body["results"][1]["MatchFound"] == "N"
    assert body["results"][1].get("Error") is True


def test_multi_customer_requests_flat_results_preserve_customer_scope(
    make_http_request, mock_embedding, mock_llm, sample_candidate, monkeypatch
):
    """Each asset is matched with its group CustomerId (never mixed)."""
    seen_customers: list[int] = []

    def _query(embedding, *, customer_id, category_id=None, asset_class_id=None, request_id=""):
        seen_customers.append(customer_id)
        row = dict(sample_candidate)
        row["customerid"] = customer_id
        return [row]

    mock_embedding()
    monkeypatch.setattr(
        "asset_master_match.services.match_service.query_masterdata",
        _query,
    )
    mock_llm(
        {
            "candidate_index": 1,
            "make_model": "8 gb ram",
            "make_model_generated": "N",
        }
    )
    resp = run_asset_master_match(
        make_http_request(
            {
                "requests": [
                    {
                        "CustomerId": 1001,
                        "assets": [
                            {"AssetName": "laptop one"},
                            {"AssetName": "laptop two"},
                        ],
                    },
                    {
                        "CustomerId": 1004,
                        "assets": [
                            {"AssetName": "pump one"},
                            {"AssetName": "pump two"},
                        ],
                    },
                ]
            }
        )
    )
    assert resp.status_code == 200
    body = _body(resp)
    assert len(body["results"]) == 4
    assert [r["CustomerId"] for r in body["results"]] == [1001, 1001, 1004, 1004]
    # Parallel workers may finish out of order; each call must still use the job's customer.
    assert sorted(seen_customers) == [1001, 1001, 1004, 1004]
    assert all(r["MatchFound"] == "Y" for r in body["results"])
    assert all(r["master"]["MakeModelId"] == 10338 for r in body["results"])
    assert body["request_id"]


def test_success_drops_caller_error_flag(mock_embedding, mock_pinecone, mock_llm, sample_candidate):
    mock_embedding()
    mock_pinecone([sample_candidate])
    mock_llm(
        {
            "candidate_index": 1,
            "make_model": "8 gb ram",
            "make_model_generated": "N",
        }
    )
    result = match_one_asset(
        {
            "AssetName": "hdd 8 gb ram",
            "Error": True,
            "Message": "from caller",
            "MatchFound": "N",
            "master": {"MakeModel": "injected"},
        },
        customer_id=1004,
        request_id="echo",
    )
    assert result["MatchFound"] == "Y"
    assert result["Message"] is None
    assert "Error" not in result
    assert result["master"]["MakeModel"] == "8 gb ram"


def test_past_deadline_skips_embed(monkeypatch):
    def _boom(*_a, **_k):
        raise AssertionError("embed should not run after the deadline")

    monkeypatch.setattr(match_service, "generate_embedding", _boom)
    result = match_one_asset(
        {"AssetName": "pump"},
        customer_id=1004,
        request_id="dead",
        deadline=time.monotonic() - 1,
    )
    assert result["Message"] == MSG_TIMED_OUT
    assert result["Error"] is True
    assert result["MatchFound"] == "N"


def test_batch_deadline_returns_finished_rows(make_http_request, monkeypatch):
    monkeypatch.setattr(match_service, "BATCH_DEADLINE_SEC", 0.4)

    def _match(asset, *, customer_id, request_id, deadline=None):
        if asset["AssetName"] == "slow":
            time.sleep(2)
        return {
            "CustomerId": customer_id,
            "AssetName": asset["AssetName"],
            "master": {"MakeModel": "kept"},
            "MatchFound": "Y",
            "MakeModelGenerated": "N",
            "Message": None,
        }

    monkeypatch.setattr(match_service, "match_one_asset", _match)
    resp = run_asset_master_match(
        make_http_request(
            {
                "CustomerId": 1004,
                "assets": [
                    {"AssetName": "fast"},
                    {"AssetName": "slow"},
                ],
            }
        )
    )
    assert resp.status_code == 200
    body = _body(resp)
    by_name = {row["AssetName"]: row for row in body["results"]}
    assert by_name["fast"]["MatchFound"] == "Y"
    assert by_name["slow"]["Message"] == MSG_TIMED_OUT
    assert by_name["slow"]["Error"] is True


def test_http_503_when_every_row_is_upstream(make_http_request, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("503 UNAVAILABLE")

    monkeypatch.setattr(match_service, "generate_embedding", _boom)
    resp = run_asset_master_match(
        make_http_request(
            {
                "CustomerId": 1004,
                "assets": [{"AssetName": "pump"}, {"AssetName": "laptop"}],
            }
        )
    )
    assert resp.status_code == 503
    body = _body(resp)
    assert body["request_id"]
    assert [row["Message"] for row in body["results"]] == [
        "Embedding service unavailable",
        "Embedding service unavailable",
    ]


def test_http_200_when_no_candidates(make_http_request, mock_embedding, mock_pinecone, mock_llm):
    mock_embedding()
    mock_pinecone([])
    mock_llm({"make_model": "unknown"})
    resp = run_asset_master_match(
        make_http_request({"CustomerId": 1004, "assets": [{"AssetName": "unknown"}]})
    )
    assert resp.status_code == 200
    body = _body(resp)
    assert body["request_id"]
    assert body["results"][0]["Message"] == "No master data candidates found"
    assert "Error" not in body["results"][0]


def test_combined_embed_query_strips_serial_from_description_only(
    mock_pinecone, mock_llm, sample_candidate, monkeypatch
):
    monkeypatch.setattr(match_service, "USE_COMBINED_EMBED_QUERY", True)
    monkeypatch.setattr(match_service, "ENABLE_LLM_REVIEW", False)
    seen: list[str] = []

    def _embed(text, request_id=""):
        seen.append(text)
        return [0.1] * 8

    monkeypatch.setattr(match_service, "generate_embedding", _embed)
    mock_pinecone([sample_candidate])
    mock_llm({"candidate_index": 1, "make_model_generated": "N"})

    name = "30 KVA UPS SYSTEM SI.No :HKC101057"
    desc = "30 KVA UPS SYSTEM SI.No :HKC101057 ,12V 65AH EXIDE POWER SAFE"
    result = match_one_asset(
        {"AssetName": name, "AssetDescription": desc},
        customer_id=1004,
        request_id="combined-clean",
    )
    assert result["MatchFound"] == "Y"
    assert len(seen) == 1
    embed_name, embed_desc = seen[0].split("\n", 1)
    assert embed_name == name
    assert "EXIDE" in embed_desc
    assert "12V" in embed_desc
    assert "65AH" in embed_desc
    assert "HKC101057" not in embed_desc
    assert "101057" not in embed_desc


def test_combined_embed_keeps_full_description_for_llm(
    mock_pinecone, sample_candidate, monkeypatch
):
    monkeypatch.setattr(match_service, "USE_COMBINED_EMBED_QUERY", True)
    monkeypatch.setattr(match_service, "ENABLE_LLM_REVIEW", True)
    seen_embed: list[str] = []
    prompts: list[str] = []

    def _embed(text, request_id=""):
        seen_embed.append(text)
        return [0.1] * 8

    def _json(prompt, request_id=""):
        prompts.append(prompt)
        return {
            "candidate_index": 1,
            "make_model": sample_candidate["makemodel"],
            "make_model_generated": "N",
        }

    monkeypatch.setattr(match_service, "generate_embedding", _embed)
    monkeypatch.setattr(match_service, "generate_json", _json)
    mock_pinecone([{**sample_candidate, "score": 0.91}])

    name = "30 KVA UPS SYSTEM SI.No :HKC101057"
    desc = "30 KVA UPS SYSTEM SI.No :HKC101057 ,12V 65AH EXIDE POWER SAFE"
    result = match_one_asset(
        {"AssetName": name, "AssetDescription": desc},
        customer_id=1004,
        request_id="combined-llm-full-desc",
    )
    assert result["MatchFound"] == "Y"
    assert len(seen_embed) == 1
    assert "HKC101057" not in seen_embed[0].split("\n", 1)[1]
    assert prompts and "HKC101057" in prompts[0]
    assert "EXIDE POWER SAFE" in prompts[0]


def test_match_debug_log_writes_when_enabled(
    mock_embedding, mock_pinecone, mock_llm, sample_candidate, monkeypatch, tmp_path
):
    log_file = tmp_path / "match_review.jsonl"
    monkeypatch.setattr(match_service, "ENABLE_MATCH_DEBUG_LOG", True)
    monkeypatch.setattr(match_service, "ENABLE_LLM_REVIEW", False)
    monkeypatch.setattr(
        "asset_master_match.utils.debug_match_log.ENABLE_MATCH_DEBUG_LOG",
        True,
    )
    monkeypatch.setattr(
        "asset_master_match.utils.debug_match_log._LOG_DIR",
        tmp_path,
    )
    monkeypatch.setattr(
        "asset_master_match.utils.debug_match_log._LOG_FILE",
        log_file,
    )
    mock_embedding()
    mock_pinecone([sample_candidate])
    mock_llm({"candidate_index": 1, "make_model_generated": "N"})
    result = match_one_asset(
        {"AssetName": "hdd 16 gb ram", "AssetDescription": "DDR4 module"},
        customer_id=1004,
        request_id="debug-log",
    )
    assert result["MatchFound"] == "Y"
    assert log_file.exists()
    line = json.loads(log_file.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert line["AssetName"] == "hdd 16 gb ram"
    assert line["search_mode"] == "two_step"
    assert "candidates_merged" in line
    assert line["final"]["MatchFound"] == "Y"


def test_wipe_populates_tracking_and_split_fields_for_laptop(
    mock_embedding, mock_pinecone, mock_llm
):
    mock_embedding()
    mock_pinecone([])
    mock_llm(
        {
            "make_model": "Apple",
            "model": "MacBook Pro 14 M3",
            "audit_indicator": "Yes",
            "tracking_method": "Active Tracking",
            "audit_method": "End Point Management",
            "split": "Y",
        }
    )
    result = match_one_asset(
        {"AssetName": "Apple MacBook Pro 14 M3", "Cost": 185000, "Count": 1},
        customer_id=2001,
        request_id="wipe-laptop",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["ModelGenerated"] == "Y"
    master = result["master"]
    assert master["MakeModel"] == "Apple"
    assert master["MakeModelId"] is None
    assert master["Model"] == "MacBook Pro 14 M3"
    assert master["ModelId"] is None
    assert master["AuditIndicator"] == "Yes"
    assert master["TrackingMethod"] == "Active Tracking"
    assert master["AuditMethod"] == "End Point Management"
    # Count=1 still returns Split="Y" because Laptop is a splittable asset type.
    assert master["Split"] == "Y"


def test_wipe_measurable_uom_vetoes_split_to_n(mock_embedding, mock_pinecone, mock_llm):
    mock_embedding()
    mock_pinecone([])
    mock_llm(
        {
            "make_model": "Granulated Sugar",
            "model": None,
            "audit_indicator": "No",
            "tracking_method": None,
            "audit_method": None,
            "split": "Y",  # LLM mistakenly said Y; UOM=KG must veto to N
        }
    )
    result = match_one_asset(
        {"AssetName": "Sugar 25 KG", "UOM": "KG", "Count": 25},
        customer_id=2001,
        request_id="wipe-sugar",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["ModelGenerated"] == "N"
    master = result["master"]
    assert master["MakeModel"] == "Granulated Sugar"
    assert master["Model"] is None
    assert master["ModelId"] is None
    assert master["AuditIndicator"] == "No"
    assert master["TrackingMethod"] is None
    assert master["AuditMethod"] is None
    assert master["Split"] == "N"


def test_wipe_invalid_tracking_pair_abstains_to_not_defined(
    mock_embedding, mock_pinecone, mock_llm
):
    mock_embedding()
    mock_pinecone([])
    mock_llm(
        {
            "make_model": "Custom industrial unit",
            "audit_indicator": "Yes",
            "tracking_method": "Passive Tracking",
            "audit_method": "GPS",  # cross-tier mismatch
            "split": "Y",
        }
    )
    result = match_one_asset(
        {"AssetName": "Custom industrial unit"},
        customer_id=2001,
        request_id="wipe-bad-pair",
    )
    master = result["master"]
    assert master["AuditIndicator"] == "Not defined"
    assert master["TrackingMethod"] is None
    assert master["AuditMethod"] is None
    assert master["Split"] == "Y"


def test_matched_and_partial_make_model_rows_omit_wipe_only_fields(
    mock_embedding, mock_pinecone, mock_llm, sample_candidate
):
    mock_embedding()
    # 1. Full match (MakeModelGenerated="N")
    mock_pinecone([sample_candidate])
    matched = match_one_asset(
        {"AssetName": "hdd 8 gb ram"},
        customer_id=1004,
        request_id="matched-omit",
    )
    assert matched["MatchFound"] == "Y"
    assert matched["MakeModelGenerated"] == "N"
    for key in ("AuditIndicator", "TrackingMethod", "AuditMethod", "Split"):
        assert key not in matched["master"]
        assert key not in matched

    # 2. Partial MakeModel generation on existing SubCategory (MatchFound="Y", MakeModelGenerated="Y")
    mock_pinecone([{**sample_candidate, "makemodel": "N/A", "model": "stale-model", "modelid": 99}])
    mock_llm({"make_model": "Voltas", "model": "2.0 Ton Inverter Cassette AC"})
    partial = match_one_asset(
        {"AssetName": "Voltas 2.0 Ton Inverter Cassette AC"},
        customer_id=1004,
        request_id="partial-omit",
    )
    assert partial["MatchFound"] == "Y"
    assert partial["MakeModelGenerated"] == "Y"
    assert partial["ModelGenerated"] == "Y"
    assert partial["master"]["MakeModel"] == "Voltas"
    assert partial["master"]["MakeModelId"] is None
    assert partial["master"]["Model"] == "2.0 Ton Inverter Cassette AC"
    assert partial["master"]["ModelId"] is None
    for key in ("AuditIndicator", "TrackingMethod", "AuditMethod", "Split"):
        assert key not in partial["master"]
        assert key not in partial


def test_asset_id_and_staging_id_return_always_and_preserve_raw_values(
    mock_embedding, mock_pinecone, sample_candidate
):
    mock_embedding()
    mock_pinecone([sample_candidate])

    # 1. Omitted -> always returned as None across matched and error rows
    matched_omitted = match_one_asset(
        {"AssetName": "hdd 8 gb ram"},
        customer_id=1004,
        request_id="id-omitted",
    )
    assert "AssetId" in matched_omitted and matched_omitted["AssetId"] is None
    assert "StagingId" in matched_omitted and matched_omitted["StagingId"] is None

    err_omitted = match_one_asset({}, customer_id=1004, request_id="id-err")
    assert err_omitted["Error"] is True
    assert "AssetId" in err_omitted and err_omitted["AssetId"] is None
    assert "StagingId" in err_omitted and err_omitted["StagingId"] is None

    # 2. Provided as int or string -> echoed back untouched
    matched_exact = match_one_asset(
        {"AssetId": 5001, "StagingId": "STG-00042", "AssetName": "hdd 8 gb ram"},
        customer_id=1004,
        request_id="id-exact",
    )
    assert matched_exact["AssetId"] == 5001 and isinstance(matched_exact["AssetId"], int)
    assert matched_exact["StagingId"] == "STG-00042"

    # 3. Alias spellings (AssetID / staggingID) -> mapped to AssetId / StagingId without duplicates
    matched_alias = match_one_asset(
        {"AssetID": "AST-99", "staggingID": 8801, "AssetName": "hdd 8 gb ram"},
        customer_id=1004,
        request_id="id-alias",
    )
    assert matched_alias["AssetId"] == "AST-99"
    assert matched_alias["StagingId"] == 8801
    assert "AssetID" not in matched_alias
    assert "staggingID" not in matched_alias


def test_match_one_generates_model_only_when_master_model_null_or_na(
    mock_embedding, mock_pinecone, mock_llm, sample_candidate
):
    mock_embedding()
    # 1. Master Model is None (e.g. HP in catalog with no model row)
    mock_pinecone(
        [{**sample_candidate, "makemodel": "HP", "makemodelid": 2626, "model": None, "score": 0.9}]
    )
    mock_llm({"model": "HP EliteBook 840 G10"})  # leading "HP " stripped
    res_null = match_one_asset(
        {"AssetName": "HP EliteBook 840 G10"},
        customer_id=1158,
        request_id="model-null",
    )
    assert res_null["MatchFound"] == "Y"
    assert res_null["MakeModelGenerated"] == "N"
    assert res_null["ModelGenerated"] == "Y"
    assert res_null["master"]["MakeModel"] == "HP"
    assert res_null["master"]["MakeModelId"] == 2626
    assert res_null["master"]["Model"] == "EliteBook 840 G10"
    assert res_null["master"]["ModelId"] is None
    for key in ("AuditIndicator", "TrackingMethod", "AuditMethod", "Split"):
        assert key not in res_null["master"]

    # 2. Master Model is explicit placeholder "N/A"
    mock_pinecone(
        [
            {
                **sample_candidate,
                "makemodel": "Dell",
                "makemodelid": 1487,
                "model": "N/A",
                "modelid": 99,
                "score": 0.88,
            }
        ]
    )
    mock_llm({"model": "Latitude 5440"})
    res_na = match_one_asset(
        {"AssetName": "Dell Latitude 5440 Laptop"},
        customer_id=1158,
        request_id="model-na",
    )
    assert res_na["MatchFound"] == "Y"
    assert res_na["MakeModelGenerated"] == "N"
    assert res_na["ModelGenerated"] == "Y"
    assert res_na["master"]["MakeModel"] == "Dell"
    assert res_na["master"]["MakeModelId"] == 1487
    assert res_na["master"]["Model"] == "Latitude 5440"
    assert res_na["master"]["ModelId"] is None


def test_match_one_generates_model_only_when_master_model_mismatches_input(
    mock_embedding, mock_pinecone, mock_llm, sample_candidate
):
    mock_embedding()
    # 1. Input has a different model (MacBook Pro 16 M3 vs catalog MacBook Air M1)
    mock_pinecone(
        [
            {
                **sample_candidate,
                "makemodel": "Apple",
                "makemodelid": 101,
                "model": "MacBook Air M1",
                "modelid": 405,
                "score": 0.87,
            }
        ]
    )
    mock_llm({"model": "MacBook Pro 16 M3"})
    res_diff = match_one_asset(
        {"AssetName": "Apple MacBook Pro 16 M3"},
        customer_id=1072,
        request_id="model-diff",
    )
    assert res_diff["MatchFound"] == "Y"
    assert res_diff["MakeModelGenerated"] == "N"
    assert res_diff["ModelGenerated"] == "Y"
    assert res_diff["master"]["MakeModel"] == "Apple"
    assert res_diff["master"]["MakeModelId"] == 101
    assert res_diff["master"]["Model"] == "MacBook Pro 16 M3"
    assert res_diff["master"]["ModelId"] is None

    # 2. Input is brand-only ("Asus Laptop") against catalog Model "VivoBook 14" -> clears wrong model
    mock_pinecone(
        [
            {
                **sample_candidate,
                "makemodel": "Asus",
                "makemodelid": 98655,
                "model": "VivoBook 14",
                "modelid": 1151,
                "score": 0.86,
            }
        ]
    )
    mock_llm({"model": None})
    res_brand_only = match_one_asset(
        {"AssetName": "Asus Laptop"},
        customer_id=1072,
        request_id="model-brand-only",
    )
    assert res_brand_only["MatchFound"] == "Y"
    assert res_brand_only["MakeModelGenerated"] == "N"
    assert res_brand_only["ModelGenerated"] == "N"
    assert res_brand_only["master"]["MakeModel"] == "Asus"
    assert res_brand_only["master"]["MakeModelId"] == 98655
    assert res_brand_only["master"]["Model"] is None
    assert res_brand_only["master"]["ModelId"] is None


def test_never_recommends_outside_caller_asset_class_or_category(
    mock_embedding, mock_pinecone, mock_llm, sample_candidate
):
    """Even a 0.99 hit under another AssetClass/Category is rejected; generates under user's input."""
    mock_embedding()
    other_class_hit = {
        **sample_candidate,
        "customerid": 1158,
        "assetclass": "CWIP - Computer Hardware and Software",
        "assetclassid": 1045,
        "category": "IT Assets",
        "categoryid": 1000,
        "subcategory": "Laptop",
        "subcategoryid": 2001,
        "makemodel": "Dell Latitude 5440",
        "makemodelid": 5001,
        "score": 0.99,
    }
    mock_pinecone([other_class_hit])
    mock_llm({"make_model": "Dell", "model": "Latitude 5440"})

    result = match_one_asset(
        {
            "AssetName": "Dell Latitude 5440 Laptop",
            "AssetClass": "Furniture & Fixture",
            "AssetClassId": 1002,
            "Category": "Furniture",
        },
        customer_id=1158,
        request_id="strict-class",
    )
    assert result["MatchFound"] == "N"
    assert result["master"]["AssetClass"] == "Furniture & Fixture"
    assert result["master"]["Category"] == "Furniture"
    assert result["master"]["AssetClassId"] == 1002
    assert result["master"]["CategoryId"] is None
    assert result["master"]["SubCategoryId"] is None
    assert result["master"]["MakeModel"] == "Dell"
    assert result["master"]["Model"] == "Latitude 5440"


def test_no_category_given_rejects_other_subcategory_and_generates_under_mapped_category(
    mock_embedding, mock_pinecone, monkeypatch
):
    """When Category is omitted and only other SubCategories exist under AssetClass,
    do NOT recommend the wrong SubCategory — generate under AssetClass's mapped Category.
    """
    monkeypatch.setattr(match_service, "ENABLE_LLM_REVIEW", True)
    monkeypatch.setattr(match_service, "ENABLE_SUBCATEGORY_GENERATION", True)
    mock_embedding()
    furniture_rows = [
        {
            "_id": "1158_table",
            "customerid": 1158,
            "assetclass": "Furniture & Fixture",
            "assetclassid": 1002,
            "category": "Furniture",
            "categoryid": 1001,
            "subcategory": "Table",
            "subcategoryid": 1000,
            "makemodel": "Decoration Black Table",
            "makemodelid": 3456,
            "model": "",
            "score": 0.76,
        },
        {
            "_id": "1158_puffy",
            "customerid": 1158,
            "assetclass": "Furniture & Fixture",
            "assetclassid": 1002,
            "category": "Furniture",
            "categoryid": 1001,
            "subcategory": "Puffies",
            "subcategoryid": 1348,
            "makemodel": "Round Puffy Blue colour",
            "makemodelid": 2727,
            "model": "",
            "score": 0.68,
        },
    ]
    mock_pinecone(furniture_rows)
    seen_subcat_prompts: list[str] = []

    def _llm(prompt, request_id=""):
        if "candidate_index" in prompt and "Candidates" in prompt:
            return {"candidate_index": 0, "make_model_generated": "N", "model_generated": "N"}
        if "sub_category" in prompt and "<asset_class>" in prompt:
            seen_subcat_prompts.append(prompt)
            return {"sub_category": "Executive Chair"}
        return {
            "make_model": "Featherlite",
            "model": "Liberate High Back",
            "audit_indicator": "Yes",
            "tracking_method": "Passive Tracking",
            "audit_method": "Barcode Audit",
            "split": "Y",
        }

    monkeypatch.setattr(match_service, "generate_json", _llm)
    result = match_one_asset(
        {
            "AssetClass": "Furniture & Fixture",
            "AssetClassId": 1002,
            "AssetName": "Featherlite Liberate High Back Chair",
        },
        customer_id=1158,
        request_id="chair-under-furniture",
    )
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"
    assert result["ModelGenerated"] == "Y"
    assert result["SubCategoryGenerated"] == "Y"
    master = result["master"]
    # Resolved AssetClassId + mapped Category/CategoryId from Furniture & Fixture hierarchy!
    assert master["AssetClass"] == "Furniture & Fixture"
    assert master["AssetClassId"] == 1002
    assert master["Category"] == "Furniture"
    assert master["CategoryId"] == 1001
    assert master["SubCategory"] == "Executive Chair"
    assert master["SubCategoryId"] is None
    assert master["MakeModel"] == "Featherlite"
    assert master["MakeModelId"] is None
    assert master["Model"] == "Liberate High Back"
    assert master["ModelId"] is None
    assert seen_subcat_prompts
    assert "<asset_class>\nFurniture & Fixture\n</asset_class>" in seen_subcat_prompts[0]
    assert "<category>\nFurniture\n</category>" in seen_subcat_prompts[0]


def test_rescues_makemodel_record_when_catalog_model_is_missing_and_score_borderline(
    mock_embedding, mock_pinecone, monkeypatch
):
    """2-letter / brand-only MakeModel ('HP' / 'MARUTI SUZUKI') with empty Model is rescued at 0.58."""
    monkeypatch.setattr(match_service, "ENABLE_LLM_REVIEW", False)
    mock_embedding()
    hp_printer_row = {
        "_id": "1158_hp_printer",
        "customerid": 1158,
        "assetclass": "Office Equipment",
        "assetclassid": 1000,
        "category": "Office Equipment",
        "categoryid": 1006,
        "subcategory": "Printer",
        "subcategoryid": 1500,
        "makemodel": "HP",
        "makemodelid": 2626,
        "model": "",
        "score": 0.58,  # below 0.64 because catalog Model is empty, but MakeModel='HP' + SubCategory='Printer' match!
    }
    mock_pinecone([hp_printer_row])
    monkeypatch.setattr(
        match_service,
        "generate_json",
        lambda *_a, **_k: {"model": "Color LaserJet Enterprise Flow MFP M681f"},
    )
    result = match_one_asset(
        {
            "AssetClass": "Office Equipment",
            "AssetClassId": 1000,
            "AssetName": "HP Color LaserJet Enterprise Flow MFP M681f Printer",
        },
        customer_id=1158,
        request_id="hp-rescue",
    )
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["ModelGenerated"] == "Y"
    assert result["master"]["AssetClassId"] == 1000
    assert result["master"]["CategoryId"] == 1006
    assert result["master"]["SubCategory"] == "Printer"
    assert result["master"]["SubCategoryId"] == 1500
    assert result["master"]["MakeModel"] == "HP"
    assert result["master"]["MakeModelId"] == 2626
    assert result["master"]["Model"] == "Color LaserJet Enterprise Flow MFP M681f"
    assert result["master"]["ModelId"] is None


def test_wipe_maps_category_under_assetclass_when_zero_hits(
    mock_embedding, mock_pinecone, mock_llm, monkeypatch
):
    """AssetClass-only + no Pinecone hits must still discover mapped Category via probe embed."""
    mock_embedding()
    mock_pinecone([])
    mock_llm(
        {
            "make_model": "Fenner",
            "model": "FGC-5",
            "mapped_category_index": 1,
            "audit_indicator": "Yes",
            "tracking_method": "Passive Tracking",
            "audit_method": "Barcode Audit",
            "split": "Y",
        }
    )

    def _fake_discover(*_a, **_k):
        return [
            {
                "assetclass": "FA-Spares",
                "assetclassid": 2616,
                "category": "Mechanical Spares",
                "categoryid": 9001,
                "categoryname": "Mechanical Spares",
                "score": 0.1,
            },
            {
                "assetclass": "FA-Spares",
                "assetclassid": 2616,
                "category": "Electrical Spares",
                "categoryid": 9002,
                "categoryname": "Electrical Spares",
                "score": 0.1,
            },
        ]

    monkeypatch.setattr(
        "asset_master_match.services.match_service._discover_scoped_hierarchy_rows",
        _fake_discover,
    )
    result = match_one_asset(
        {
            "AssetName": "FA-Spares",
            "AssetDescription": "GEAR COUPLING FGC-5 FENNER",
            "AssetClass": "FA-Spares",
            "AssetClassId": 2616,
        },
        customer_id=1045,
        request_id="wipe-map-cat",
    )
    assert result["MatchFound"] == "N"
    assert result["Message"] == "No master data candidates found"
    assert result["master"]["AssetClassId"] == 2616
    assert result["master"]["Category"] == "Mechanical Spares"
    assert result["master"]["CategoryId"] == 9001


def test_asset_class_id_required():
    missing = match_one_asset(
        {"AssetName": "Ambulance", "AssetClassId": None},
        customer_id=1001,
        request_id="acid-missing",
    )
    assert missing.get("Error") is True
    assert missing["Message"] == "AssetClassId is required"
    assert missing["master"] is None

    invalid = match_one_asset(
        {"AssetName": "Ambulance", "AssetClassId": "Vehicles"},
        customer_id=1001,
        request_id="acid-invalid",
    )
    assert invalid.get("Error") is True
    assert invalid["Message"] == "AssetClassId must be a whole number"
    assert invalid["master"] is None


def test_generation_config_blank_defaults_to_y(mock_embedding, mock_pinecone, mock_llm):
    mock_embedding()
    mock_pinecone([])
    mock_llm({"make_model": "Ambulance"})
    result = match_one_asset(
        {"AssetName": "Ambulance", "GenerationConfig": ""},
        customer_id=1001,
        request_id="gc-empty",
    )
    assert result.get("Error") is not True
    assert result["GenerationConfig"] == "Y"
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "Y"


def test_generation_config_n_no_hits_echoes_input_same_shape(
    mock_embedding, mock_pinecone, mock_llm
):
    mock_embedding()
    mock_pinecone([])
    mock_llm({"make_model": "SHOULD_NOT_BE_USED"})
    result = match_one_asset(
        {
            "AssetName": "Ambulance",
            "AssetDescription": "Emergency vehicle",
            "AssetClass": "Vehicles",
            "AssetClassId": 2024,
            "Category": "Vehicles.",
            "CategoryId": 1397,
            "GenerationConfig": "N",
        },
        customer_id=1001,
        request_id="gc-n",
    )
    assert result["GenerationConfig"] == "N"
    assert result["AssetName"] == "Ambulance"
    assert result["AssetClass"] == "Vehicles"
    assert result["AssetClassId"] == 2024
    assert result["Category"] == "Vehicles."
    assert result["CategoryId"] == 1397
    assert result["master"] is None
    assert result["MatchFound"] == "N"
    assert result["MakeModelGenerated"] == "N"
    assert result["ModelGenerated"] == "N"
    assert result["SubCategoryGenerated"] == "N"
    assert result["Message"] is None
    assert "Error" not in result


def test_generation_config_n_catalog_match_same_shape(
    mock_embedding, mock_pinecone, sample_candidate
):
    mock_embedding()
    mock_pinecone([sample_candidate])
    result = match_one_asset(
        {"AssetName": "8 gb ram", "GenerationConfig": "N"},
        customer_id=1004,
        request_id="gc-n-match",
    )
    assert result["GenerationConfig"] == "N"
    assert result["MatchFound"] == "Y"
    assert result["MakeModelGenerated"] == "N"
    assert result["ModelGenerated"] == "N"
    assert result["SubCategoryGenerated"] == "N"
    assert result["master"]["MakeModel"] == "8 gb ram"
    assert result["master"]["MakeModelId"] == 10338
    assert result["Message"] is None
