"""派罗欣说明书：丁香页面是 SSR，解析时要保留编号行才能拆出两条适应症。"""
from __future__ import annotations

import agent
import dxy_source


def test_dxy_label_parses_numbered_interferon_indications():
    lines = [
        "适应症",
        "1. 慢性乙型肝炎",
        "本品适用于治疗成人慢性乙型肝炎。",
        "2. 慢性丙型肝炎",
        "本品适用于治疗之前未接受过治疗的慢性丙型肝炎成年患者。",
        "用法用量",
        "本品须由有经验的医师开始治疗。",
    ]
    data = dxy_source._label_data_from_lines(lines, "https://dxy.example/pegasys")
    assert data is not None
    assert "1.慢性乙型肝炎" in data["indications"]
    assert "2.慢性丙型肝炎" in data["indications"]
    prod = {
        "generic_name": "聚乙二醇干扰素α-2a注射液",
        "brand_name": "派罗欣",
        "manufacturer": "pharmaand GmbH",
        "indications": [],
    }
    agent._merge_indications_from_text(
        prod, data["indications"], data["usage"])
    assert {item["indication_short"] for item in prod["indications"]} == {
        "慢性乙型肝炎", "慢性丙型肝炎",
    }


def test_dxy_search_html_parses_result_card():
    html = (
        '<a href="/pc/drug/p0uHULEutJs8C6D6dwihSBA">'
        '<div>派罗欣</div><div>（聚乙二醇干扰素α-2a注射液）</div>'
        '<div>厂商：Roche Pharma (Schweiz) Ltd.</div></a>'
    )
    results = dxy_source._parse_search_html(html)
    assert results[0]["url"].startswith("https://drugs.dxy.cn/pc/drug/")
    assert results[0]["title"] == "派罗欣"
    assert results[0]["manufacturer"] == "Roche Pharma (Schweiz) Ltd."
