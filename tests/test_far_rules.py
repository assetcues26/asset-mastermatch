"""Unit tests for FAR tracking-config and split-vs-measure rules."""

from __future__ import annotations

import pytest

from asset_master_match.core.far_rules import (
    AUDIT_METHODS_BY_TIER,
    canonical_uom,
    extract_uom_from_asset,
    infer_tracking_config,
    is_countable_uom,
    is_measurable_uom,
    resolve_asset_tracking,
    resolve_split_flag,
    resolve_tracking_config,
)


class TestResolveTrackingConfig:
    @pytest.mark.parametrize(
        ("tracking_method", "audit_method"),
        [
            ("Manual Tracking", "Manual Audit"),
            ("Manual Tracking", "Title Deed Verification"),
            ("Manual Tracking", "Self Certification"),
            ("Passive Tracking", "Barcode Audit"),
            ("Passive Tracking", "RFID Audit"),
            ("Active Tracking", "GPS"),
            ("Active Tracking", "RTLS"),
            ("Active Tracking", "End Point Management"),
        ],
    )
    def test_valid_yes_tier_pairs_accepted(self, tracking_method: str, audit_method: str):
        assert resolve_tracking_config(
            {
                "audit_indicator": "Yes",
                "tracking_method": tracking_method,
                "audit_method": audit_method,
            }
        ) == ("Yes", tracking_method, audit_method)

    def test_all_eight_audit_methods_covered(self):
        total = sum(len(methods) for methods in AUDIT_METHODS_BY_TIER.values())
        assert total == 8

    @pytest.mark.parametrize(
        ("tracking_method", "audit_method"),
        [
            ("Passive Tracking", "GPS"),
            ("Active Tracking", "Barcode Audit"),
            ("Manual Tracking", "RFID Audit"),
            ("Active Tracking", "Manual Audit"),
            ("Passive Tracking", "Title Deed Verification"),
        ],
    )
    def test_cross_tier_mismatch_abstains(self, tracking_method: str, audit_method: str):
        assert resolve_tracking_config(
            {
                "audit_indicator": "Yes",
                "tracking_method": tracking_method,
                "audit_method": audit_method,
            }
        ) == ("Not defined", None, None)

    def test_yes_missing_tracking_or_audit_method_abstains(self):
        assert resolve_tracking_config(
            {"audit_indicator": "Yes", "tracking_method": None, "audit_method": "Barcode Audit"}
        ) == ("Not defined", None, None)
        assert resolve_tracking_config(
            {
                "audit_indicator": "Yes",
                "tracking_method": "Passive Tracking",
                "audit_method": None,
            }
        ) == ("Not defined", None, None)

    def test_no_and_not_defined_with_null_methods_accepted(self):
        assert resolve_tracking_config(
            {"audit_indicator": "No", "tracking_method": None, "audit_method": None}
        ) == ("No", None, None)
        assert resolve_tracking_config(
            {"audit_indicator": "Not defined", "tracking_method": None, "audit_method": None}
        ) == ("Not defined", None, None)

    @pytest.mark.parametrize("indicator", ["No", "Not defined"])
    def test_non_yes_with_non_null_methods_abstains(self, indicator: str):
        assert resolve_tracking_config(
            {
                "audit_indicator": indicator,
                "tracking_method": "Passive Tracking",
                "audit_method": "Barcode Audit",
            }
        ) == ("Not defined", None, None)
        assert resolve_tracking_config(
            {
                "audit_indicator": indicator,
                "tracking_method": None,
                "audit_method": "GPS",
            }
        ) == ("Not defined", None, None)

    def test_case_insensitive_and_legacy_list_coercion(self):
        assert resolve_tracking_config(
            {
                "audit_indicator": "yes",
                "tracking_method": ["active tracking"],
                "audit_method": ["end point management"],
            }
        ) == ("Yes", "Active Tracking", "End Point Management")

    def test_missing_or_unknown_values_abstain(self):
        assert resolve_tracking_config(None) == ("Not defined", None, None)
        assert resolve_tracking_config({}) == ("Not defined", None, None)
        assert resolve_tracking_config({"audit_indicator": "Parent linked"}) == (
            "Not defined",
            None,
            None,
        )
        assert resolve_tracking_config(
            {
                "audit_indicator": "Yes",
                "tracking_method": "Active Tracking",
                "audit_method": "Magic Scanner",
            }
        ) == ("Not defined", None, None)


class TestInferTrackingConfig:
    @pytest.mark.parametrize(
        ("name", "description", "asset_class", "expected"),
        [
            ("ELECTRIC OVEN", "", "", ("Yes", "Passive Tracking", "Barcode Audit")),
            ("PEDESTAL FAN", "", "Furniture", ("Yes", "Passive Tracking", "Barcode Audit")),
            ("Apple MacBook Pro 14", "", "Computers", ("Yes", "Passive Tracking", "Barcode Audit")),
            (
                "Dell OptiPlex desktop",
                "includes office license",
                "IT Assets",
                ("Yes", "Passive Tracking", "Barcode Audit"),
            ),
            (
                "Adobe Photoshop license",
                "",
                "Software",
                ("Yes", "Manual Tracking", "Self Certification"),
            ),
            ("Office 365 subscription", "", "", ("Yes", "Manual Tracking", "Self Certification")),
            ("Tata truck", "", "Vehicles", ("Yes", "Active Tracking", "GPS")),
            ("Land Rover Defender", "", "", ("Yes", "Active Tracking", "GPS")),
            ("Yard forklift", "", "", ("Yes", "Active Tracking", "GPS")),
            ("Warehouse forklift", "", "", ("Yes", "Active Tracking", "RTLS")),
            ("CNC lathe", "", "", ("Yes", "Active Tracking", "RTLS")),
            ("Voltas cassette AC", "", "", ("Yes", "Manual Tracking", "Manual Audit")),
            ("Window AC", "", "", ("Yes", "Passive Tracking", "Barcode Audit")),
            ("Diesel generator", "", "", ("Yes", "Manual Tracking", "Manual Audit")),
            ("Freehold land", "", "", ("Yes", "Manual Tracking", "Title Deed Verification")),
            ("Building works", "", "", ("Yes", "Manual Tracking", "Title Deed Verification")),
            ("Dell PowerEdge rack server", "", "", ("Yes", "Passive Tracking", "RFID Audit")),
            ("Windows server license", "", "", ("Yes", "Manual Tracking", "Self Certification")),
            ("Project salary", "", "", ("Not defined", None, None)),
            ("Sugar 25 KG", "", "", ("No", None, None)),
            ("Car lift", "", "", ("Yes", "Manual Tracking", "Manual Audit")),
            ("Furnace oil", "", "", ("No", None, None)),
        ],
    )
    def test_asset_text_picks_the_pair(self, name, description, asset_class, expected):
        assert (
            infer_tracking_config(
                asset_name=name,
                asset_description=description,
                asset_class=asset_class,
            )
            == expected
        )

    def test_measurable_uom_forces_no_audit(self):
        assert infer_tracking_config(asset_name="Laptop", uom="KG") == ("No", None, None)

    def test_model_pair_cannot_override_a_named_asset(self):
        assert resolve_asset_tracking(
            {
                "audit_indicator": "Yes",
                "tracking_method": "Active Tracking",
                "audit_method": "End Point Management",
            },
            asset_name="Dell Latitude laptop",
        ) == ("Yes", "Passive Tracking", "Barcode Audit")


class TestSplitAndUomRules:
    @pytest.mark.parametrize(
        "uom",
        ["KG", "KGS.", "Litre", "Meter", "Sq. Ft", "FT2", "HR", "TON", "m3", "kwh"],
    )
    def test_measurable_uom_vetoes_split_to_n(self, uom: str):
        assert is_measurable_uom(uom)
        assert resolve_split_flag("Y", uom=uom) == "N"
        assert resolve_split_flag(True, uom=uom) == "N"
        assert resolve_split_flag(None, uom=uom) == "N"

    @pytest.mark.parametrize("uom", ["EA", "NOS", "NOS.", "PCS", "SET", "Unit", "Box"])
    def test_countable_uom_respects_llm_verdict(self, uom: str):
        assert is_countable_uom(uom)
        assert resolve_split_flag("Y", uom=uom) == "Y"
        assert resolve_split_flag("N", uom=uom) == "N"
        assert resolve_split_flag(None, uom=uom) == "Y"

    def test_boolean_and_yes_no_coerced(self):
        assert resolve_split_flag("Yes") == "Y"
        assert resolve_split_flag(True) == "Y"
        assert resolve_split_flag("No") == "N"
        assert resolve_split_flag(False) == "N"

    def test_unknown_uom_defaults_to_n_when_llm_abstains(self):
        assert canonical_uom("PALLET-XYZ") == "palletxyz"
        assert resolve_split_flag(None, uom="PALLET-XYZ") == "N"
        # Explicit LLM Y still wins for non-measurable custom packaging codes.
        assert resolve_split_flag("Y", uom="PALLET-XYZ") == "Y"

    def test_extract_uom_case_insensitive(self):
        assert extract_uom_from_asset({"AssetName": "Sugar", "UOM": "KG"}) == "KG"
        assert extract_uom_from_asset({"AssetName": "Laptop", "uom": "NOS"}) == "NOS"
        assert extract_uom_from_asset({"AssetName": "Laptop"}) is None
