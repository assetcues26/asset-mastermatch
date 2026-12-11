"""500 end-to-end cases for pending suggestions, plus the dev/prod wall."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from asset_master_match.core.product_key import canonical_product_key
from asset_master_match.services import pending_suggestions as pending
from asset_master_match.services.match_service import match_one_asset
from asset_master_match.services.pending_suggestions import (
    DEV_TABLE,
    PROD_TABLE,
    MemoryPendingStore,
    SuggestionKey,
    env_matches_site,
    make_suggestion_key,
    table_name_for_env,
)

_REUSE = 100
_DISTINCT = 70
_CUSTOMER = 50
_CLASS = 50
_CATEGORY = 50
_PUNCT = 50
_SPEC = 40
_MASTER = 40
_GENERATION_N = 30
_LEAK = 20


@dataclass(frozen=True)
class Case:
    id: str
    scenario: str
    kind: str
    customer_id: int
    other_customer_id: int
    class_id: int
    other_class_id: int
    category_id: int
    other_category_id: int
    name: str
    other_name: str


def _case(index: int, scenario: str, kind: str, name: str, other_name: str) -> Case:
    return Case(
        id=f"{scenario}-{index:03d}",
        scenario=scenario,
        kind=kind,
        customer_id=7000 + index,
        other_customer_id=8000 + index,
        class_id=100 + (index % 17),
        other_class_id=500 + (index % 17),
        category_id=1000 + index,
        other_category_id=2000 + index,
        name=name,
        other_name=other_name,
    )


def build_cases() -> list[Case]:
    cases: list[Case] = []
    for index in range(1, _REUSE + 1):
        cases.append(
            _case(
                index,
                "same-product-reused",
                "reuse",
                f"HP Victus Line {index}",
                f"hp victus line {index} 15",
            )
        )
    for index in range(1, _DISTINCT + 1):
        cases.append(
            _case(
                index,
                "different-product-new-suggestion",
                "distinct",
                f"HP Victus Alpha {index}",
                f"HP Pavilion Alpha {index}",
            )
        )
    for index in range(1, _CUSTOMER + 1):
        cases.append(
            _case(
                index,
                "customer-isolation",
                "isolate_customer",
                f"Pedestal Fan Model {index}",
                f"Pedestal Fan Model {index}",
            )
        )
    for index in range(1, _CLASS + 1):
        cases.append(
            _case(
                index,
                "asset-class-isolation",
                "isolate_class",
                f"Office Chair Model {index}",
                f"Office Chair Model {index}",
            )
        )
    for index in range(1, _CATEGORY + 1):
        cases.append(
            _case(
                index,
                "category-isolation",
                "isolate_category",
                f"Electric Oven Model {index}",
                f"Electric Oven Model {index}",
            )
        )
    for index in range(1, _PUNCT + 1):
        cases.append(
            _case(
                index,
                "punctuation-and-case",
                "reuse",
                f"HP-Victus/Pro {index}",
                f"HP VICTUS PRO {index}",
            )
        )
    for index in range(1, _SPEC + 1):
        cases.append(
            _case(
                index,
                "spec-tokens-ignored",
                "reuse",
                f"Dell Latitude Family {index} 16GB",
                f"dell latitude family {index}",
            )
        )
    for index in range(1, _MASTER + 1):
        cases.append(
            _case(
                index,
                "master-hit-skips-pending",
                "master",
                f"Approved Laptop {index}",
                f"Approved Laptop {index}",
            )
        )
    for index in range(1, _GENERATION_N + 1):
        cases.append(
            _case(
                index,
                "generation-off-skips-pending",
                "generation_n",
                f"Hidden Laptop {index}",
                f"Hidden Laptop {index}",
            )
        )
    for index in range(1, _LEAK + 1):
        cases.append(
            _case(
                index,
                "dev-prod-tables-isolated",
                "leak",
                f"Shared Name {index}",
                f"Shared Name {index}",
            )
        )
    return cases


CASES = build_cases()


def test_case_catalog_covers_500_rows_and_names_every_scenario():
    assert len(CASES) == 500
    assert len({case.id for case in CASES}) == 500
    assert {case.scenario for case in CASES} == {
        "same-product-reused",
        "different-product-new-suggestion",
        "customer-isolation",
        "asset-class-isolation",
        "category-isolation",
        "punctuation-and-case",
        "spec-tokens-ignored",
        "master-hit-skips-pending",
        "generation-off-skips-pending",
        "dev-prod-tables-isolated",
    }


def test_product_key_collapses_the_flipkart_example():
    assert canonical_product_key("HP Victus") == "hp victus"
    assert canonical_product_key("hp victus 15") == "hp victus"
    assert canonical_product_key("HP VICTUS") == "hp victus"
    assert canonical_product_key("HP Victus Gaming Laptop 16GB") == "hp victus"
    assert canonical_product_key("HP Pavilion 15") == "hp pavilion"


def test_table_names_are_fixed_and_cross_site_writes_are_refused():
    assert table_name_for_env("dev") == DEV_TABLE
    assert table_name_for_env("prod") == PROD_TABLE
    assert DEV_TABLE != PROD_TABLE
    with pytest.raises(ValueError):
        table_name_for_env("staging")
    assert env_matches_site("dev", None) is True
    assert env_matches_site("dev", "Assetregistry-dev") is True
    assert env_matches_site("prod", "Assetregistry-dev") is False
    assert env_matches_site("prod", "Assetregistry-prod") is True
    assert env_matches_site("dev", "Assetregistry-prod") is False


def _wipe_calls(prompts: list[str]) -> int:
    return sum(1 for prompt in prompts if '"mapped_category_index"' in prompt)


def _run_asset(
    *,
    name: str,
    customer_id: int,
    class_id: int,
    category_id: int,
    generation: str,
    request_id: str,
) -> dict:
    return match_one_asset(
        {
            "AssetName": name,
            "AssetClassId": class_id,
            "AssetClass": "CP",
            "Category": "IT Assets",
            "CategoryId": category_id,
            "GenerationConfig": generation,
        },
        customer_id=customer_id,
        request_id=request_id,
    )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.id)
def test_pending_suggestion_scenario(case: Case, monkeypatch, mock_embedding, mock_pinecone):
    store = MemoryPendingStore(table_name=DEV_TABLE)
    other_store = MemoryPendingStore(table_name=PROD_TABLE)
    monkeypatch.setattr(
        "asset_master_match.services.match_service.get_pending_store",
        lambda: store,
    )
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    prompts: list[str] = []

    def _llm(prompt, request_id=""):
        del request_id
        prompts.append(prompt)
        serial = len(prompts)
        if "make_model" in prompt:
            return {
                "make_model": f"Make {serial}",
                "model": f"Model {serial}",
                "mapped_category_index": 1,
                "sub_category": f"Sub {serial}",
            }
        return {"sub_category": f"Sub {serial}"}

    monkeypatch.setattr("asset_master_match.services.match_service.generate_json", _llm)
    mock_embedding()

    if case.kind == "leak":
        key = make_suggestion_key(
            customer_id=case.customer_id,
            asset_class_id=case.class_id,
            category_id=case.category_id,
            category="IT Assets",
            asset_name=case.name,
        )
        assert key is not None
        first = store.get_or_create(
            key,
            lambda: pending.PendingSuggestion(
                make_model="HP Victus",
                model=None,
                model_generated="N",
                sub_category="Laptop",
                sub_generated="Y",
                category="IT Assets",
                category_id=case.category_id,
            ),
        )
        second = other_store.get_or_create(
            key,
            lambda: pending.PendingSuggestion(
                make_model="OTHER",
                model="X",
                model_generated="Y",
                sub_category="OTHER SUB",
                sub_generated="Y",
                category="Other",
                category_id=case.other_category_id,
            ),
        )
        assert store.table_name == DEV_TABLE
        assert other_store.table_name == PROD_TABLE
        assert first.make_model == "HP Victus"
        assert first.sub_category == "Laptop"
        assert second.make_model == "OTHER"
        assert (
            key.token not in other_store.rows or other_store.rows[key.token].make_model == "OTHER"
        )
        assert store.rows[key.token].make_model == "HP Victus"
        assert store.rows[key.token] is not other_store.rows[key.token]
        return

    if case.kind == "master":
        mock_pinecone(
            [
                {
                    "customerid": case.customer_id,
                    "assetclass": "CP",
                    "assetclassid": case.class_id,
                    "category": "IT Assets",
                    "categoryid": case.category_id,
                    "subcategory": "Laptop",
                    "subcategoryid": 4242,
                    "makemodel": "HP Victus",
                    "makemodelid": 5151,
                    "model": "15",
                    "modelid": 6161,
                    "score": 0.95,
                }
            ]
        )
        result = _run_asset(
            name=case.name,
            customer_id=case.customer_id,
            class_id=case.class_id,
            category_id=case.category_id,
            generation="Y",
            request_id=case.id,
        )
        assert result["MatchFound"] == "Y"
        assert result["master"]["AssetClassId"] == case.class_id
        assert result["master"]["SubCategory"] == "Laptop"
        assert result["master"]["SubCategoryId"] == 4242
        assert result["master"]["MakeModel"] == "HP Victus"
        assert store.rows == {}
        assert _wipe_calls(prompts) == 0
        return

    mock_pinecone([])
    if case.kind == "generation_n":
        result = _run_asset(
            name=case.name,
            customer_id=case.customer_id,
            class_id=case.class_id,
            category_id=case.category_id,
            generation="N",
            request_id=case.id,
        )
        assert result["master"] is None
        assert result["MakeModelGenerated"] == "N"
        assert result["SubCategoryGenerated"] == "N"
        assert store.rows == {}
        assert prompts == []
        return

    first = _run_asset(
        name=case.name,
        customer_id=case.customer_id,
        class_id=case.class_id,
        category_id=case.category_id,
        generation="Y",
        request_id=f"{case.id}-a",
    )
    second_customer = case.customer_id
    second_class = case.class_id
    second_category = case.category_id
    second_name = case.other_name
    if case.kind == "isolate_customer":
        second_customer = case.other_customer_id
    elif case.kind == "isolate_class":
        second_class = case.other_class_id
    elif case.kind == "isolate_category":
        second_category = case.other_category_id
    second = _run_asset(
        name=second_name,
        customer_id=second_customer,
        class_id=second_class,
        category_id=second_category,
        generation="Y",
        request_id=f"{case.id}-b",
    )

    assert first["MatchFound"] == "N"
    assert second["MatchFound"] == "N"
    assert first["master"]["AssetClassId"] == case.class_id
    assert second["master"]["AssetClassId"] == second_class
    assert first["master"]["SubCategoryId"] is None
    assert second["master"]["SubCategoryId"] is None
    assert first["master"]["MakeModelId"] is None
    assert first["SubCategoryGenerated"] == "Y"

    if case.kind == "reuse":
        assert _wipe_calls(prompts) == 1
        assert len(store.rows) == 1
        assert second["master"]["MakeModel"] == first["master"]["MakeModel"]
        assert second["master"]["Model"] == first["master"]["Model"]
        assert second["master"]["SubCategory"] == first["master"]["SubCategory"]
        assert second["master"]["CategoryId"] == case.category_id
        return

    assert _wipe_calls(prompts) == 2
    assert len(store.rows) == 2
    assert second["master"]["MakeModel"] != first["master"]["MakeModel"]
    assert second["master"]["SubCategory"] != first["master"]["SubCategory"]


def test_fifty_parallel_rows_generate_once(monkeypatch, mock_embedding, mock_pinecone):
    store = MemoryPendingStore()
    monkeypatch.setattr(
        "asset_master_match.services.match_service.get_pending_store",
        lambda: store,
    )
    monkeypatch.setattr(
        "asset_master_match.services.match_service.ENABLE_SUBCATEGORY_GENERATION",
        True,
    )
    prompts: list[str] = []

    def _llm(prompt, request_id=""):
        del request_id
        prompts.append(prompt)
        serial = len(prompts)
        if "make_model" in prompt:
            return {
                "make_model": f"HP Victus {serial}",
                "model": "15",
                "sub_category": "Laptop",
            }
        return {"sub_category": f"Laptop {serial}"}

    monkeypatch.setattr("asset_master_match.services.match_service.generate_json", _llm)
    mock_embedding()
    mock_pinecone([])

    from concurrent.futures import ThreadPoolExecutor

    names = ["HP Victus", "hp victus 15", "HP VICTUS", "HP Victus Gaming Laptop 16GB"]
    names.extend(f"HP Victus {suffix}" for suffix in ("15-fa1123", "16GB RAM", "SERIES"))
    while len(names) < 50:
        names.append(f"HP-Victus/{len(names)}")

    def _one(index: int) -> dict:
        return match_one_asset(
            {
                "AssetName": names[index],
                "AssetClassId": 42,
                "Category": "IT Assets",
                "CategoryId": 7,
                "GenerationConfig": "Y",
            },
            customer_id=1026,
            request_id=f"batch-{index}",
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_one, range(50)))

    makes = {row["master"]["MakeModel"] for row in results}
    subs = {row["master"]["SubCategory"] for row in results}
    assert len(makes) == 1
    assert len(subs) == 1
    assert _wipe_calls(prompts) == 1
    assert len(store.rows) == 1
    assert all(row["master"]["AssetClassId"] == 42 for row in results)
    assert all(row["master"]["SubCategoryId"] is None for row in results)
    assert all(row["master"]["MakeModelId"] is None for row in results)


def test_suggestion_key_changes_when_customer_class_or_category_changes():
    base = SuggestionKey(1, 10, 20, "IT Assets", "hp victus")
    assert (
        make_suggestion_key(
            customer_id=1,
            asset_class_id=10,
            category_id=20,
            category="IT Assets",
            asset_name="HP Victus 15",
        ).token
        == base.token
    )  # type: ignore[union-attr]
    assert (
        make_suggestion_key(
            customer_id=2,
            asset_class_id=10,
            category_id=20,
            category="IT Assets",
            asset_name="HP Victus",
        ).token
        != base.token
    )
