"""疾病图谱按需生成（read links -> think -> structured tree）的定向测试。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import disease_atlas


def _evidence():
    return [
        {
            "id": "S1",
            "title": "WHO 分类原文",
            "url": "https://example.com/who",
            "kind": "configured",
            "site_name": "WHO",
            "date": "2020",
            "text": "高级别浆液性癌约占70%～80%；浆液性交界性肿瘤微乳头亚型属于交界性病变。",
        },
        {
            "id": "S2",
            "title": "儿童队列",
            "url": "https://example.com/pediatric",
            "kind": "web_search",
            "text": "儿童非霍奇金淋巴瘤中 Burkitt 淋巴瘤占50%。",
        },
    ]


def test_atlas_messages_use_raw_evidence_and_mark_draft_untrusted():
    messages = disease_atlas.build_atlas_messages(
        "卵巢癌",
        "overview",
        "总览分型",
        ["S1"],
        [],
        "待核验草稿：交界性肿瘤属于恶性。",
        _evidence(),
    )
    assert messages[0]["role"] == "system"
    assert "资深医学分类学专家" in messages[0]["content"]
    assert "不要照抄" in messages[0]["content"]
    assert "最新权威指南" in messages[0]["content"]
    assert "公认医学知识补全分类结构" in messages[0]["content"]
    assert "不得根据模型知识或记忆填写任何百分比" in messages[0]["content"]
    assert "图谱给用户看的文字不得出现来源编号" in messages[0]["content"]
    user = messages[1]["content"]
    assert "[S1] 标题：WHO 分类原文" in user
    assert "日期：2020" in user
    assert "高级别浆液性癌约占70%～80%" in user
    assert "待核验草稿" in user
    assert "不是标准答案" in user


def test_clean_generated_tree_verifies_pct_against_cited_raw_sources():
    payload = {
        "branches": [
            {
                "label": "浆液性肿瘤",
                "pct": "",
                "detail": "按良性、交界性和恶性分类；S1",
                "sources": ["S1"],
                "children": [
                    {
                        "label": "高级别浆液性癌",
                        "pct": "70%-80%",
                        "detail": "",
                        "sources": ["S1"],
                        "children": [],
                    },
                    {
                        "label": "带口径前缀的高级别浆液性癌",
                        "pct": "占上皮性卵巢癌的70%～80%",
                        "detail": "",
                        "sources": ["S1"],
                        "children": [],
                    },
                    {
                        "label": "浆液性交界性肿瘤微乳头亚型",
                        "pct": "",
                        "detail": "属于交界性病变",
                        "sources": ["S1"],
                        "children": [],
                    },
                ],
            },
            {
                "label": "错误挂载的儿童占比",
                "pct": "50%",
                "detail": "",
                "sources": ["S1"],
                "children": [],
            },
            {
                "label": "不存在的来源",
                "pct": "30%",
                "detail": "",
                "sources": ["S99"],
                "children": [],
            },
            {
                "label": "模型知识补全的结构",
                "pct": "",
                "detail": "依据权威分类与公认医学知识补全",
                "sources": [],
                "children": [{"label": "其他癌", "pct": "", "detail": "", "sources": [], "children": []}],
            },
            {
                "label": "模型知识不能补占比",
                "pct": "60%",
                "detail": "",
                "sources": [],
                "children": [],
            },
        ],
        "rootDetail": "卵巢肿瘤",
        "notes": ["占比口径：占上皮性卵巢癌；S1", "草稿来源S2，仅作参考"],
    }
    tree, dropped = disease_atlas._clean_generated_tree(payload, _evidence())
    assert tree["branches"][0]["children"][0]["pct"] == "70%-80%"
    assert tree["branches"][0]["children"][1]["pct"] == "占上皮性卵巢癌的70%～80%"
    assert tree["branches"][0]["children"][2]["detail"] == "属于交界性病变"
    assert tree["branches"][0]["detail"] == "按良性、交界性和恶性分类"
    assert tree["branches"][1]["pct"] == ""
    assert tree["branches"][2]["pct"] == ""
    assert tree["branches"][3]["label"] == "模型知识补全的结构"
    assert tree["branches"][3]["children"][0]["label"] == "其他癌"
    assert tree["branches"][4]["pct"] == ""
    assert len(dropped) == 3
    assert any("未能在所引用的原始资料中核对" in note for note in tree["notes"])
    assert all("sources" not in node for node in tree["branches"])
    assert all("S1" not in str(note) and "S2" not in str(note) for note in tree["notes"])


def test_clean_generated_tree_unwraps_repeated_disease_root():
    payload = {
        "branches": [
            {
                "label": "卵巢癌",
                "pct": "",
                "detail": "卵巢肿瘤总体分类说明",
                "sources": [],
                "children": [
                    {"label": "上皮性肿瘤", "pct": "", "detail": "", "sources": [], "children": []},
                    {"label": "性索-间质肿瘤", "pct": "", "detail": "", "sources": [], "children": []},
                ],
            }
        ],
        "rootDetail": "",
        "notes": [],
    }
    tree, dropped = disease_atlas._clean_generated_tree(payload, _evidence(), "卵巢癌")
    assert dropped == []
    assert [item["label"] for item in tree["branches"]] == ["上皮性肿瘤", "性索-间质肿瘤"]
    assert "卵巢肿瘤总体分类说明" in tree["rootDetail"]


def test_generate_atlas_refetches_links_and_calls_think(monkeypatch):
    calls = {}
    sources = [
        {
            "id": "S1",
            "title": "来源页面",
            "url": "https://example.com/article",
            "kind": "web_search",
            "used": True,
        }
    ]

    def fake_fetch(url):
        calls["fetched_url"] = url
        return {
            "ok": True,
            "title": "页面原始标题",
            "url": url,
            "text": "原始资料：高级别浆液性癌约占70%~80%，低级别浆液性癌约占5%~10%。",
        }

    def fake_chat(messages, **kwargs):
        calls["messages"] = messages
        calls["kwargs"] = kwargs
        payload = {
            "branches": [
                {
                    "label": "浆液性癌",
                    "pct": "",
                    "detail": "",
                    "sources": ["S1"],
                    "children": [
                        {"label": "高级别浆液性癌", "pct": "70%-80%", "sources": ["S1"], "children": []},
                        {"label": "低级别浆液性癌", "pct": "5%-10%", "sources": ["S1"], "children": []},
                    ],
                }
            ],
            "rootDetail": "按原始资料生成",
            "notes": ["占比口径：占上皮性卵巢癌"],
        }
        return SimpleNamespace(
            text=json.dumps(payload, ensure_ascii=False),
            provider="qwen",
            model="qwen3.7-plus",
            usage={"prompt_tokens": 100, "completion_tokens": 50, "reasoning_tokens": 20},
            latency_ms=1234,
        )

    monkeypatch.setattr(disease_atlas.disease_search, "_fetch_provided_source", fake_fetch)
    monkeypatch.setattr(disease_atlas.llm_client, "chat", fake_chat)
    result = disease_atlas.generate_disease_atlas(
        "卵巢癌",
        "overview",
        "总览分型",
        ["S1"],
        [],
        "草稿：高级别浆液性癌 70%-80%",
        sources,
    )
    assert calls["fetched_url"] == "https://example.com/article"
    assert "原始资料：高级别浆液性癌约占70%~80%" in calls["messages"][1]["content"]
    assert calls["kwargs"]["stage"] == "think"
    assert calls["kwargs"]["thinking"] is True
    assert calls["kwargs"]["thinking_budget"] == disease_atlas.ATLAS_THINKING_BUDGET
    assert calls["kwargs"]["json_mode"] is True
    assert result["ok"] is True
    assert result["tree"]["branches"][0]["children"][0]["pct"] == "70%-80%"
    assert result["tree"]["generator"] == "think"
    assert result["tree"]["model"] == "qwen3.7-plus"
    assert result["tree"]["source_ids"] == ["S1"]
    assert result["source_ids"] == ["S1"]


def test_load_atlas_evidence_reports_failed_links(monkeypatch):
    monkeypatch.setattr(
        disease_atlas.disease_search,
        "_fetch_provided_source",
        lambda url: (
            {"ok": True, "title": "正常来源", "text": "这里有足够长的原始资料正文用于图谱生成，包含分型层级与对应占比。"}
            if "ok" in url
            else {"ok": False, "error": "ValueError: HTTP 403"}
        ),
    )
    evidence, warnings = disease_atlas.load_atlas_evidence(
        "测试病",
        [
            {"id": "S1", "title": "正常", "url": "https://example.com/ok", "kind": "web_search"},
            {"id": "S2", "title": "打不开", "url": "https://example.com/blocked", "kind": "web_search"},
        ],
    )
    assert [item["id"] for item in evidence] == ["S1"]
    assert len(warnings) == 1 and "S2" in warnings[0]


def test_atlas_generation_rejects_empty_sources():
    with pytest.raises(ValueError, match="没有可用于生成图谱的有效来源"):
        disease_atlas.generate_disease_atlas("卵巢癌", "overview", "总览分型", [], [], "草稿", [])
