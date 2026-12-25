"""基础名同时命中 α-2a / α-2b 等多个 NMPA 亚型时，应分别建档。"""
from __future__ import annotations

import agent
import nmpa_source


def test_nmpa_variant_key_splits_interferon_subtypes():
    assert nmpa_source._variant_key("聚乙二醇干扰素α-2a注射液", "聚乙二醇干扰素α") == "聚乙二醇干扰素α-2a"
    assert nmpa_source._variant_key("聚乙二醇干扰素α-2b注射液", "聚乙二醇干扰素α") == "聚乙二醇干扰素α-2b"
    assert nmpa_source._variant_key("奥马珠单抗α", "奥马珠单抗") == "奥马珠单抗"


def test_variant_query_names_expands_base_name(monkeypatch):
    monkeypatch.setattr(nmpa_source, "lookup_variants", lambda name: [
        {"found": True, "product_name": "聚乙二醇干扰素α-2a注射液"},
        {"found": True, "product_name": "聚乙二醇干扰素α-2b注射液"},
    ])
    assert agent._variant_query_names(
        "聚乙二醇干扰素α", {"product_name": "聚乙二醇干扰素α-2a注射液"}
    ) == ["聚乙二醇干扰素α-2a", "聚乙二醇干扰素α-2b"]
    assert agent._variant_query_names(
        "聚乙二醇干扰素α-2a", {"product_name": "聚乙二醇干扰素α-2a注射液"}
    ) == ["聚乙二醇干扰素α-2a"]


def test_lookup_variants_groups_subtypes(monkeypatch):
    store = {}

    def fake_rows(browser, name, scope, all_pages=True):
        rows = nmpa_source.NmpaRows()
        if scope == "境外生产药品":
            rows.append({
                "product_name": "聚乙二醇干扰素α-2a注射液",
                "reg_no": "国药准字SJ20150054",
                "manufacturer": "F. Hoffmann-La Roche Ltd.",
                "code": "",
            })
        else:
            rows.append({
                "product_name": "聚乙二醇干扰素α-2b注射液",
                "reg_no": "国药准字S20160001",
                "manufacturer": "厦门特宝生物工程股份有限公司",
                "code": "",
            })
            rows.append({
                "product_name": "聚乙二醇干扰素α-2b注射液",
                "reg_no": "国药准字S20174005",
                "manufacturer": "厦门特宝生物工程股份有限公司",
                "code": "",
            })
        rows.total = len(rows)
        return rows

    pick_calls = []

    def fake_pick(browser, search_name, scope, matches, total, details):
        pick_calls.append((scope, len(matches)))
        row = matches[0]
        brand = "派罗欣" if "-2a" in row["product_name"] else "派格宾"
        return ({
            "found": True, "scope": scope, "search_total": total,
            "product_name": row["product_name"], "brand_name": brand,
            "manufacturer": row["manufacturer"], "holder": row["manufacturer"],
            "reg_no": row["reg_no"], "dosage_form": "注射剂",
            "specification": "", "reg_category": "",
        }, row)

    monkeypatch.setattr(nmpa_source, "_ensure_nmpa_available", lambda: None)
    monkeypatch.setattr(nmpa_source.C, "_get_browser", lambda: object())
    monkeypatch.setattr(nmpa_source, "_read_cache", lambda path: store.get(path))
    monkeypatch.setattr(nmpa_source, "_write_cache", lambda path, data: store.setdefault(path, data))
    monkeypatch.setattr(nmpa_source, "_open_and_search", fake_rows)
    monkeypatch.setattr(nmpa_source, "_pick_origin_candidate", fake_pick)
    monkeypatch.setattr(nmpa_source, "_merge_same_product_specs", lambda *args, **kwargs: None)

    results = nmpa_source.lookup_variants("聚乙二醇干扰素α")
    assert [row["product_name"] for row in results] == [
        "聚乙二醇干扰素α-2a注射液", "聚乙二醇干扰素α-2b注射液",
    ]
    assert [row["brand_name"] for row in results] == ["派罗欣", "派格宾"]
    assert pick_calls == [("境外生产药品", 1), ("境内生产药品", 2)]


def test_domestic_interferon_variant_marked_origin(monkeypatch):
    products = [{
        "generic_name": "聚乙二醇干扰素α-2b注射液",
        "manufacturer": "厦门特宝生物工程股份有限公司",
        "origin_type": "",
        "indications": [],
    }]
    monkeypatch.setattr(agent.nmpa_source, "lookup", lambda name: {
        "found": True, "scope": "境内生产药品", "reg_category": "",
        "product_name": "聚乙二醇干扰素α-2b注射液", "brand_name": "派格宾",
        "holder": "", "manufacturer": "厦门特宝生物工程股份有限公司",
        "reg_no": "国药准字S20160001", "dosage_form": "注射剂", "specification": "",
    })
    agent._apply_nmpa_origin_preliminary(products, "聚乙二醇干扰素α-2b注射液")
    assert products[0]["origin_type"] == "原研"


def test_pegasys_origin_manufacturer_uses_production_unit():
    products = []
    agent._add_nmpa_originator(products, "聚乙二醇干扰素α-2a", {
        "found": True, "scope": "境外生产药品", "reg_category": "",
        "product_name": "聚乙二醇干扰素α-2a注射液", "brand_name": "派罗欣",
        "holder": "pharmaand GmbH", "manufacturer": "F. Hoffmann-La Roche Ltd.",
        "dosage_form": "注射剂", "specification": "135μg/0.5ml/支；180μg/0.5ml/支",
        "reg_no": "国药准字SJ20150054", "approved_date": "2020-11-06",
    })
    assert products[0]["origin_type"] == "原研"
    assert products[0]["manufacturer"] == "罗氏"


def test_expansion_keeps_both_originators(monkeypatch):
    real_impl = agent._fetch_new_drug_impl
    calls = []

    def fake_impl(name, progress_callback=None, known_indications=None, _allow_variant_expansion=True):
        calls.append((name, _allow_variant_expansion))
        is_a = "-2a" in name
        return {
            "products": [{
                "generic_name": name,
                "brand_name": "派罗欣" if is_a else "派格宾",
                "manufacturer": "F. Hoffmann-La Roche Ltd." if is_a else "厦门特宝生物工程股份有限公司",
                "origin_type": "原研",
                "indications": [],
            }],
            "generics_total": 0, "generics_added": 0, "generics_truncated": False,
            "query_name_used": "",
        }

    monkeypatch.setattr(agent, "_lookup_nmpa", lambda name: (
        {"found": True, "product_name": "聚乙二醇干扰素α-2a注射液"}, name,
    ))
    monkeypatch.setattr(agent, "_variant_query_names", lambda name, nmpa: [
        "聚乙二醇干扰素α-2a", "聚乙二醇干扰素α-2b",
    ])
    monkeypatch.setattr(agent.cde_source, "browser_error", lambda: "")
    monkeypatch.setattr(agent, "_fetch_new_drug_impl", fake_impl)

    data = real_impl("聚乙二醇干扰素α")
    assert calls == [
        ("聚乙二醇干扰素α-2a", False),
        ("聚乙二醇干扰素α-2b", False),
    ]
    assert {item["generic_name"] for item in data["products"]} == {
        "聚乙二醇干扰素α-2a", "聚乙二醇干扰素α-2b",
    }
    assert all(item["origin_type"] == "原研" for item in data["products"])
