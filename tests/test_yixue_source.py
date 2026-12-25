"""医学百科来源：通用名页应能拆出多条适应症，并接入说明书补充链。"""
from __future__ import annotations

import agent
import yixue_source


def test_yixue_page_extracts_numbered_indications():
    html = """
    <html><head><title>测试药 - 医学百科</title></head><body>
    <div class="mw-parser-output">
      <h1>测试药</h1>
      <p>测试药商品名为测试欣。</p>
      <h2>适应症</h2>
      <p>慢性乙型肝炎 ：本品适用于治疗成人慢性乙型肝炎。</p>
      <p>慢性丙型肝炎 ：本品适用于治疗慢性丙型肝炎。</p>
      <p>治疗本病时本品最好与利巴韦林联合使用。</p>
      <h2>用法用量</h2>
      <p>每次 180μg，每周 1 次。</p>
    </div>
    </body></html>
    """
    data = yixue_source._parse_page(html, "测试药")
    assert data is not None
    assert data["title"] == "测试药"
    assert data["brand_cn"] == "测试欣"
    assert data["indications"] == ["慢性乙型肝炎", "慢性丙型肝炎"]
    assert "180μg" in data["usage"]


def test_supplement_chain_uses_yixue(monkeypatch):
    prod = {
        "generic_name": "测试药",
        "brand_name": "测试欣",
        "manufacturer": "测试厂家",
        "china_approval_date": "",
        "indications": [],
        "manual_url": "",
    }
    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {})
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: None)
    monkeypatch.setattr(agent.yixue_source, "fetch_drug", lambda *a, **k: {
        "brand_cn": "测试欣",
        "indications": ["慢性乙型肝炎", "慢性丙型肝炎"],
        "usage": "每日一次",
    })
    monkeypatch.setattr(agent.baike_source, "fetch_drug", lambda *a, **k: {})
    monkeypatch.setattr(agent.ypk39_source, "fetch", lambda *a, **k: None)

    agent._supplement_public_sources([prod])
    assert {item["indication_short"] for item in prod["indications"]} == {
        "慢性乙型肝炎", "慢性丙型肝炎",
    }
    assert all(item["dosage_full"] == "每日一次" for item in prod["indications"])
