"""Tests for prompt builders / loader."""

from asset_master_match.prompts.builders import (
    build_make_and_model_prompt,
    build_model_only_prompt,
    build_select_candidate_prompt,
    build_select_prompt,
    build_subcategory_prompt,
    build_wipe_master_prompt,
    format_candidates_for_prompt,
)
from asset_master_match.prompts.loader import load_prompt


def test_load_select_prompt_template():
    text = load_prompt(
        "select_master_match.md",
        asset_name="x",
        asset_description="desc-y",
        candidate_summary="y",
    )
    assert "AssetName" in text or "asset" in text.lower()
    assert "<asset_name>" in text
    assert "</asset_name>" in text
    assert "<asset_description>" in text
    assert "</asset_description>" in text
    assert "<candidates>" in text
    assert "x" in text
    assert "desc-y" in text
    assert "y" in text
    assert "candidate_index" in text
    assert "reason" not in text
    assert "untrusted" in text.lower() or "DATA only" in text
    assert "PRIMARY" in text
    assert "none fit" in text


def test_format_candidates_includes_index(sample_candidate):
    summary = format_candidates_for_prompt([sample_candidate])
    assert "CandidateIndex=1" in summary
    assert "MakeModel=8 gb ram" in summary
    assert "Model=" in summary
    assert "ModelId=None" in summary
    assert "CategoryId=1039" in summary


def test_format_candidates_includes_model(sample_candidate):
    row = {**sample_candidate, "model": "test1", "modelid": 1151}
    summary = format_candidates_for_prompt([row])
    assert "Model=test1" in summary
    assert "ModelId=1151" in summary


def test_build_select_prompt(sample_candidate):
    prompt = build_select_prompt("hdd 16 gb ram", [sample_candidate])
    assert "hdd 16 gb ram" in prompt
    assert "CandidateIndex=1" in prompt
    assert "<asset_name>" in prompt
    assert "<asset_description>" in prompt
    assert "(none)" in prompt
    assert "reason" not in prompt


def test_build_select_prompt_includes_description(sample_candidate):
    prompt = build_select_prompt(
        "hdd 16 gb ram",
        [sample_candidate],
        asset_description="DDR4 16GB server module",
    )
    assert "DDR4 16GB server module" in prompt
    assert "(none)" not in prompt.split("<asset_description>")[1].split("</asset_description>")[0]


def test_format_candidates_caps_long_fields(sample_candidate):
    row = {**sample_candidate, "makemodel": "M" * 500}
    summary = format_candidates_for_prompt([row])
    assert "M" * 200 in summary
    assert "M" * 201 not in summary


def test_build_select_candidate_prompt(sample_candidate):
    prompt = build_select_candidate_prompt(
        "Dining Table 900x900x750",
        [sample_candidate],
        asset_description="Dining Table, White table top",
    )
    assert "Dining Table 900x900x750" in prompt
    assert "CandidateIndex=1" in prompt
    assert "make_model_generated" in prompt
    assert "model_generated" in prompt
    assert "candidate_index" in prompt
    assert "do NOT write MakeModel" in prompt


def test_build_model_only_prompt():
    prompt = build_model_only_prompt(
        "HP EliteBook 840 G10",
        asset_description="Intel Core i7 16GB RAM",
        make_model="HP",
    )
    assert "HP EliteBook 840 G10" in prompt
    assert "Intel Core i7 16GB RAM" in prompt
    assert "<existing_make_model>\nHP\n</existing_make_model>" in prompt
    assert '"model"' in prompt
    assert "untrusted" in prompt.lower() or "DATA only" in prompt


def test_build_subcategory_prompt():
    prompt = build_subcategory_prompt(
        "Building works",
        asset_description="Leasehold Improvement",
    )
    assert "Building works" in prompt
    assert "Leasehold Improvement" in prompt
    assert "sub_category" in prompt


def test_build_wipe_master_prompt_includes_context():
    prompt = build_wipe_master_prompt(
        "Apple MacBook Pro 14",
        asset_description="M3 Pro 18GB 512GB",
        asset={
            "Category": "IT Assets",
            "Cost": 185000,
            "Count": 1,
            "UOM": "NOS",
        },
    )
    assert "Apple MacBook Pro 14" in prompt
    assert "M3 Pro 18GB 512GB" in prompt
    assert "Category=IT Assets" in prompt
    assert "Cost=185000" in prompt
    assert "Count=1" in prompt
    assert "UOM=NOS" in prompt
    assert "sub_category" in prompt
    assert "<existing_subcategories>\n(none)\n</existing_subcategories>" in prompt
    assert "<asset_class>" in prompt
    assert '"model"' in prompt
    assert "audit_method" not in prompt
    assert "untrusted" in prompt.lower() or "DATA only" in prompt


def test_build_make_and_model_prompt():
    prompt = build_make_and_model_prompt(
        "Apple MacBook Pro 14 M3",
        asset_description="18GB RAM 512GB SSD",
    )
    assert "Apple MacBook Pro 14 M3" in prompt
    assert "18GB RAM 512GB SSD" in prompt
    assert '"make_model"' in prompt
    assert '"model"' in prompt
    assert "untrusted" in prompt.lower() or "DATA only" in prompt
