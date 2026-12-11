"""Unit tests for FAR tracking-config and split-vs-measure rules."""

from __future__ import annotations

import pytest

from asset_master_match.core.far_rules import (
    AUDIT_METHODS,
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
            ("Indirect Tracking", "SELF_CERTIFICATION"),
            ("Direct Tracking", "MANUAL"),
            ("Direct Tracking", "BARCODE"),
            ("Direct Tracking", "RFID"),
            ("Direct Tracking", "BARCODE_RFID"),
            ("Active Tracking", "GPS"),
            ("Active Tracking", "RTLS"),
            ("Active Tracking", "END_MANAGEMENT"),
        ],
    )
    def test_valid_yes_tier_pairs_accepted(self, tracking_method: str, audit_method: str):
        assert resolve_tracking_config(
            {
                "audit_indicator": "YES",
                "tracking_method": tracking_method,
                "audit_method": audit_method,
            }
        ) == ("YES", tracking_method, audit_method)

    def test_each_code_belongs_to_one_tracking_method(self):
        seen: set[str] = set()
        for methods in AUDIT_METHODS_BY_TIER.values():
            assert methods.isdisjoint(seen)
            assert len(methods) >= 1
            seen.update(methods)
        assert seen == set(AUDIT_METHODS)
        assert len(AUDIT_METHODS) == 8

    def test_display_names_become_codes(self):
        assert resolve_tracking_config(
            {
                "audit_indicator": "Yes",
                "tracking_method": "Direct Tracking",
                "audit_method": "QR",
            }
        ) == ("YES", "Direct Tracking", "BARCODE")
        assert resolve_tracking_config(
            {
                "audit_indicator": "Yes",
                "tracking_method": "Direct Tracking",
                "audit_method": "QR+RFID",
            }
        ) == ("YES", "Direct Tracking", "BARCODE_RFID")
        assert resolve_tracking_config(
            {
                "audit_indicator": "Yes",
                "tracking_method": "Passive Tracking",
                "audit_method": "Barcode Audit",
            }
        ) == ("YES", "Direct Tracking", "BARCODE")
        assert resolve_tracking_config(
            {
                "audit_indicator": "Yes",
                "tracking_method": "Manual Tracking",
                "audit_method": "Self Certification",
            }
        ) == ("YES", "Indirect Tracking", "SELF_CERTIFICATION")

    @pytest.mark.parametrize(
        ("tracking_method", "audit_method"),
        [
            ("Direct Tracking", "GPS"),
            ("Active Tracking", "BARCODE"),
            ("Indirect Tracking", "RFID"),
            ("Active Tracking", "MANUAL"),
            ("Direct Tracking", "SELF_CERTIFICATION"),
            ("Indirect Tracking", "QR+RFID"),
        ],
    )
    def test_cross_tier_mismatch_abstains(self, tracking_method: str, audit_method: str):
        assert resolve_tracking_config(
            {
                "audit_indicator": "YES",
                "tracking_method": tracking_method,
                "audit_method": audit_method,
            }
        ) == ("NOTDEFINED", None, None)

    def test_more_than_one_audit_method_abstains(self):
        assert resolve_tracking_config(
            {
                "audit_indicator": "YES",
                "tracking_method": "Direct Tracking",
                "audit_method": ["BARCODE", "RFID"],
            }
        ) == ("NOTDEFINED", None, None)

    def test_yes_missing_tracking_or_audit_method_abstains(self):
        assert resolve_tracking_config(
            {"audit_indicator": "YES", "tracking_method": None, "audit_method": "BARCODE"}
        ) == ("NOTDEFINED", None, None)
        assert resolve_tracking_config(
            {
                "audit_indicator": "YES",
                "tracking_method": "Direct Tracking",
                "audit_method": None,
            }
        ) == ("NOTDEFINED", None, None)

    def test_no_and_not_defined_with_null_methods_accepted(self):
        assert resolve_tracking_config(
            {"audit_indicator": "NO", "tracking_method": None, "audit_method": None}
        ) == ("NO", None, None)
        assert resolve_tracking_config(
            {"audit_indicator": "Not Defined", "tracking_method": None, "audit_method": None}
        ) == ("NOTDEFINED", None, None)

    @pytest.mark.parametrize("indicator", ["NO", "NOTDEFINED"])
    def test_non_yes_with_non_null_methods_abstains(self, indicator: str):
        assert resolve_tracking_config(
            {
                "audit_indicator": indicator,
                "tracking_method": "Direct Tracking",
                "audit_method": "BARCODE",
            }
        ) == ("NOTDEFINED", None, None)
        assert resolve_tracking_config(
            {
                "audit_indicator": indicator,
                "tracking_method": None,
                "audit_method": "GPS",
            }
        ) == ("NOTDEFINED", None, None)

    def test_case_insensitive_and_legacy_list_coercion(self):
        assert resolve_tracking_config(
            {
                "audit_indicator": "yes",
                "tracking_method": ["active tracking"],
                "audit_method": ["end point management"],
            }
        ) == ("YES", "Active Tracking", "END_MANAGEMENT")

    def test_missing_or_unknown_values_abstain(self):
        assert resolve_tracking_config(None) == ("NOTDEFINED", None, None)
        assert resolve_tracking_config({}) == ("NOTDEFINED", None, None)
        assert resolve_tracking_config({"audit_indicator": "Parent linked"}) == (
            "NOTDEFINED",
            None,
            None,
        )
        assert resolve_tracking_config(
            {
                "audit_indicator": "YES",
                "tracking_method": "Active Tracking",
                "audit_method": "Magic Scanner",
            }
        ) == ("NOTDEFINED", None, None)
        assert resolve_tracking_config(
            {
                "audit_indicator": "YES",
                "tracking_method": "Manual Tracking",
                "audit_method": "Title Deed Verification",
            }
        ) == ("NOTDEFINED", None, None)


class TestInferTrackingConfig:
    @pytest.mark.parametrize(
        ("name", "description", "asset_class", "expected"),
        [
            ("ELECTRIC OVEN", "", "", ("YES", "Direct Tracking", "BARCODE")),
            ("PEDESTAL FAN", "", "Furniture", ("YES", "Direct Tracking", "BARCODE")),
            ("Apple MacBook Pro 14", "", "Computers", ("YES", "Direct Tracking", "BARCODE")),
            (
                "Dell OptiPlex desktop",
                "includes office license",
                "IT Assets",
                ("YES", "Direct Tracking", "BARCODE"),
            ),
            (
                "Adobe Photoshop license",
                "",
                "Software",
                ("YES", "Indirect Tracking", "SELF_CERTIFICATION"),
            ),
            ("Office 365 subscription", "", "", ("YES", "Indirect Tracking", "SELF_CERTIFICATION")),
            ("Tata truck", "", "Vehicles", ("YES", "Active Tracking", "GPS")),
            ("Land Rover Defender", "", "", ("YES", "Active Tracking", "GPS")),
            ("Yard forklift", "", "", ("YES", "Active Tracking", "GPS")),
            ("Warehouse forklift", "", "", ("YES", "Active Tracking", "RTLS")),
            ("CNC lathe", "", "", ("YES", "Active Tracking", "RTLS")),
            ("Voltas cassette AC", "", "", ("YES", "Direct Tracking", "MANUAL")),
            ("Window AC", "", "", ("YES", "Direct Tracking", "BARCODE")),
            ("Diesel generator", "", "", ("YES", "Direct Tracking", "MANUAL")),
            ("Freehold land", "", "", ("YES", "Indirect Tracking", "SELF_CERTIFICATION")),
            ("Building works", "", "", ("YES", "Indirect Tracking", "SELF_CERTIFICATION")),
            ("Dell PowerEdge rack server", "", "", ("YES", "Direct Tracking", "BARCODE_RFID")),
            ("Core switch 48 port", "", "", ("YES", "Direct Tracking", "BARCODE_RFID")),
            ("HPE blade server", "", "", ("YES", "Direct Tracking", "BARCODE_RFID")),
            ("NetApp storage array", "", "", ("YES", "Direct Tracking", "BARCODE_RFID")),
            ("Brocade SAN switch", "", "", ("YES", "Direct Tracking", "BARCODE_RFID")),
            ("Dell tower server", "", "", ("YES", "Direct Tracking", "BARCODE")),
            ("Office network switch", "", "", ("YES", "Direct Tracking", "BARCODE")),
            ("Windows server license", "", "", ("YES", "Indirect Tracking", "SELF_CERTIFICATION")),
            ("Project salary", "", "", ("NOTDEFINED", None, None)),
            ("Sugar 25 KG", "", "", ("NO", None, None)),
            ("Car lift", "", "", ("YES", "Direct Tracking", "MANUAL")),
            ("Furnace oil", "", "", ("NO", None, None)),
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
        assert infer_tracking_config(asset_name="Laptop", uom="KG") == ("NO", None, None)

    def test_model_pair_cannot_override_a_named_asset(self):
        assert resolve_asset_tracking(
            {
                "audit_indicator": "Yes",
                "tracking_method": "Active Tracking",
                "audit_method": "End Point Management",
            },
            asset_name="Dell Latitude laptop",
        ) == ("YES", "Direct Tracking", "BARCODE")

    def test_inferred_audit_method_is_one_code(self):
        indicator, tracking, audit = infer_tracking_config(asset_name="Dell rack server")
        assert indicator == "YES"
        assert tracking == "Direct Tracking"
        assert audit == "BARCODE_RFID"
        assert audit in AUDIT_METHODS_BY_TIER[tracking]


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
