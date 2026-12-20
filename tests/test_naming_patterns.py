"""Behavior of the name signal alone, without a database or profiler integration."""

import json

import pytest

from metrickite.modeling.naming import NamingPatterns


def _tables(**columns):
    return {
        name: {"columns": [{"name": c} for c in names.split()]}
        for name, names in columns.items()
    }


@pytest.mark.parametrize(
    "prefixes,suffix",
    [
        (("br", "mx", "onl", "g", "cal"), "sid"),
        (("new_a", "new_b", "new_c", "catalogue", "lookup"), "pointer"),
    ],
)
def test_discovery_survives_renaming_without_constraints(prefixes, suffix):
    facts = dict(zip(("branch", "market", "online"), prefixes[:3]))
    g, cal = prefixes[3:]
    tables = _tables(
        **{
            name: f"{p}_prod_{suffix} {p}_sold_day_{suffix} {p}_ship_day_{suffix} {p}_amount"
            for name, p in facts.items()
        },
        products=(
            f"{g}_product_{suffix} {g}_product_id {g}_brand_id {g}_price {g}_effective_from"
        ),
        dim_day=f"{cal}_day_{suffix} {cal}_year {cal}_date",
    )
    original = json.dumps(tables)
    patterns = NamingPatterns(tables, {})
    for fact, prefix in facts.items():
        for word, table, key, role in (
            ("prod", "products", f"{g}_product", None),
            ("sold_day", "dim_day", f"{cal}_day", "sold"),
            ("ship_day", "dim_day", f"{cal}_day", "ship"),
        ):
            result = patterns.match(fact, f"{prefix}_{word}_{suffix}", table, f"{key}_{suffix}")
            assert 0 < result["score"] <= 1
            assert result["role"] == role
            assert not result["needs_review"] and not result["conflicts"]
            evidence = result["evidence"]
            assert evidence["source_prefix"] == prefix
            assert evidence["target_prefix"] == (g if table == "products" else cal)
            assert evidence["suffix_basis"] == "repeated_across_tables"
            assert evidence["target_suffix"] == suffix
            assert json.loads(json.dumps(result)) == result
    assert json.dumps(tables) == original


def test_repeated_suffix_is_learned_across_owners_not_from_a_single_wide_table():
    tables = _tables(
        events="ev_vendor_tag ev_region_tag ev_cost",
        vendors="v_vendor_tag v_badge_tag v_name",
    )
    pair = ("events", "ev_vendor_tag", "vendors", "v_vendor_tag")
    weak = NamingPatterns(tables, {}).match(*pair)
    assert weak["needs_review"]
    assert "unproven_key_suffix" in weak["conflicts"]

    tables.update(_tables(regions="r_region_tag r_name"))
    learned = NamingPatterns(tables, {}).match(*pair)
    assert not learned["needs_review"]
    assert learned["score"] > weak["score"]


def test_abbreviations_keep_role_and_disambiguate_shared_key_names():
    tables = _tables(
        movements="m_last_billing_addr_key m_bp_key m_szone_key m_zone_key m_count",
        address="a_address_key a_label",
        business_partner="p_business_partner_key p_name",
        supplier_zone="sz_zone_key sz_name",
        buyer_zone="bz_zone_key bz_name",
    )
    patterns = NamingPatterns(tables, {})
    for source, table, target, role in (
        ("m_last_billing_addr_key", "address", "a_address_key", "last_billing"),
        ("m_bp_key", "business_partner", "p_business_partner_key", None),
        ("m_szone_key", "supplier_zone", "sz_zone_key", None),
    ):
        match = patterns.match("movements", source, table, target)
        assert match["score"] > 0 and not match["needs_review"]
        assert match["role"] == role
    wrong = patterns.match("movements", "m_szone_key", "buyer_zone", "bz_zone_key")
    assert wrong["score"] == 0
    ambiguous = patterns.match("movements", "m_zone_key", "supplier_zone", "sz_zone_key")
    assert ambiguous["needs_review"]
    assert ambiguous["evidence"]["competing_tables"] == ["buyer_zone", "supplier_zone"]


def test_declarations_anchor_an_unfamiliar_suffix_and_exclude_partial_keys():
    tables = _tables(
        orders="o_area_token o_site_token o_line o_total",
        areas="a_area_token a_code",
        sites="s_site_token s_version",
    )
    constraints = {
        "areas": {"unique_keys": [["a_area_token"]]},
        "sites": {"primary_keys": [["s_site_token", "s_version"]]},
    }
    patterns = NamingPatterns(tables, constraints)
    declared = patterns.match("orders", "o_area_token", "areas", "a_area_token")
    assert not declared["needs_review"]
    assert declared["evidence"]["target_key"] == "declared_unique"
    partial = patterns.match("orders", "o_site_token", "sites", "s_site_token")
    assert partial["score"] == 0 and "composite_part" in partial["conflicts"]


def test_entity_and_suffix_must_both_agree_even_with_a_declared_key():
    tables = _tables(
        orders="o_product_rid o_batch_rid o_product_price o_count o_product_id",
        products="p_product_rid p_product_id p_brand_id p_product_price p_version",
    )
    constraints = {"products": {"primary_keys": [["p_product_rid"]]}}
    patterns = NamingPatterns(tables, constraints)
    key = patterns.match("orders", "o_product_rid", "products", "p_product_rid")
    assert key["score"] > 0 and key["evidence"]["target_key"] == "declared_primary"
    for source, target, conflict in (
        ("o_batch_rid", "p_product_rid", "entity_mismatch"),
        ("o_product_price", "p_product_rid", "key_suffix_mismatch"),
        ("o_product_rid", "p_brand_id", "entity_mismatch"),
        ("o_product_rid", "p_product_id", "key_suffix_mismatch"),
        ("o_product_price", "p_product_price", "undeclared_alternative"),
        ("o_product_id", "p_product_rid", "key_suffix_mismatch"),
        ("o_count", "p_product_rid", "insufficient_entity"),
    ):
        weak = patterns.match("orders", source, "products", target)
        assert weak["score"] == 0 and weak["needs_review"]
        assert conflict in weak["conflicts"]


def test_different_reference_and_primary_key_endings_and_mixed_case():
    tables = _tables(
        deliveries="txOriginDepotFk txDestinationDepotFk txAmount",
        depots="D_DEPOT_PK D_CITY",
    )
    patterns = NamingPatterns(tables, {"depots": {"primary_keys": [["D_DEPOT_PK"]]}})
    for role in ("Origin", "Destination"):
        found = patterns.match("deliveries", f"tx{role}DepotFk", "depots", "D_DEPOT_PK")
        assert found["role"] == role.lower()
        assert found["score"] > 0 and not found["needs_review"]


def test_one_column_key_and_repeated_entity_do_not_erase_the_entity():
    tables = _tables(
        invoices="inv_vendor_ref inv_billing_region_ref inv_total",
        vendors="v_vendor_ref v_vendor_name",
        regions="lookup_region_pointer",
    )
    patterns = NamingPatterns(tables, {"regions": {"primary_keys": [["lookup_region_pointer"]]}})
    vendor = patterns.match("invoices", "inv_vendor_ref", "vendors", "v_vendor_ref")
    assert vendor["evidence"]["target_prefix"] == "v"
    assert vendor["evidence"]["entity"] == "vendor" and not vendor["needs_review"]
    region = patterns.match("invoices", "inv_billing_region_ref", "regions", "lookup_region_pointer")
    assert region["role"] == "billing" and not region["needs_review"]


def test_repeated_measures_and_secondary_attributes_are_not_keys():
    tables = _tables(
        lines="l_brand_id l_product_price l_product_id l_fee",
        products="p_product_id p_brand_id p_product_price",
        services="s_service_id s_service_price s_tier",
    )
    patterns = NamingPatterns(tables, {})
    for word in ("brand_id", "product_price"):
        result = patterns.match("lines", f"l_{word}", "products", f"p_{word}")
        assert result["score"] == 0 and result["needs_review"]
    assert not patterns.match("lines", "l_product_id", "products", "p_product_id")["needs_review"]


def test_bare_descriptive_column_is_distinct_from_an_anonymous_one():
    tables = _tables(accounts="id country", regions="country region")
    match = NamingPatterns(tables, {}).match("accounts", "country", "regions", "country")
    assert "insufficient_entity" not in match["conflicts"]
    assert match["evidence"]["entity"] == "country"
    assert match["needs_review"] and "missing_key_suffix" in match["conflicts"]


def test_anonymous_names_do_not_supply_a_relationship_even_with_a_primary_key():
    tables = _tables(t1="a_c1_id a_c2_id a_x", t2="b_c1_id b_y")
    patterns = NamingPatterns(tables, {"t2": {"primary_keys": [["b_c1_id"]]}})
    result = patterns.match("t1", "a_c1_id", "t2", "b_c1_id")
    assert result["score"] == 0
    assert result["role"] is None
    assert result["needs_review"] and "insufficient_entity" in result["conflicts"]
