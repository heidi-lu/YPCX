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


def _baseline_tree():
    return {
        "branches": [
            {
                "label": "浆液性肿瘤",
                "pct": "",
                "detail": "",
                "children": [
                    {"label": "高级别浆液性癌", "pct": "", "detail": "", "children": []},
                    {"label": "低级别浆液性癌", "pct": "", "detail": "", "children": []},
                ],
            }
        ],
        "rootDetail": "完整结构",
        "notes": [],
    }


def test_knowledge_prompt_requires_complete_structure_not_simplified():
    messages = disease_atlas.build_atlas_knowledge_messages(
        "卵巢癌", "overview", "总览分型", "草稿：高级别浆液性癌约占70%～80%"
    )
    system = messages[0]["content"]
    user = messages[1]["content"]
    assert "不得简化" in system
    assert "具体实体/亚型" in system
    assert "不能只在 detail 中用顿号罗列" in system
    assert "pct 必须是空字符串" in system
    assert "不得把其他器官的模板生搬硬套" in system
    assert "特定分类标准/版本" in system
    assert "不得把草稿/标题未涵盖的其他大类并入图谱" in system
    assert "不得因为草稿较简略而缩小图谱范围或省略大类" in system
    assert "节点唯一与层级归属" in system
    assert "树状图必须一层一层向下展开" in system
    assert "三阴性型（TNBC）" in system
    assert "HER2-enriched" in system
    assert "不得简化" in user
    assert "若 mode 为 overview 或标题含“总览/概览/概述”" in user
    assert "草稿：高级别浆液性癌约占70%～80%" in user


def test_annotation_messages_keep_full_structure_and_raw_evidence():
    messages = disease_atlas.build_atlas_messages(
        "卵巢癌",
        "overview",
        "总览分型",
        ["S1"],
        [],
        _evidence(),
        _baseline_tree(),
        "草稿：高级别浆液性癌约占70%～80%",
    )
    assert messages[0]["role"] == "system"
    assert "第二步：资料校准与占比标注" in messages[0]["content"]
    assert "不得简化" in messages[0]["content"]
    assert "范围优先" in messages[0]["content"]
    assert "必须返回本次范围内全部节点的完整最终树 JSON" in messages[0]["content"]
    assert "最新权威指南" in messages[0]["content"]
    assert "不得根据模型知识或记忆填写任何百分比" in messages[0]["content"]
    assert "图谱给用户看的文字不得出现来源编号" in messages[0]["content"]
    assert "节点唯一与层级归属" in messages[0]["content"]
    assert "树状图必须一层一层向下展开" in messages[0]["content"]
    user = messages[1]["content"]
    assert "第一步生成的完整基础图谱" in user
    assert "草稿：高级别浆液性癌约占70%～80%" in user
    assert "超出范围的分支不保留" in user
    assert "高级别浆液性癌" in user
    assert "必须保留全部节点，不得简化" in user
    assert "[S1] 标题：WHO 分类原文" in user
    assert "日期：2020" in user
    assert "高级别浆液性癌约占70%～80%" in user


def test_select_atlas_evidence_variant_limits_to_primary_sources():
    selected = disease_atlas.select_atlas_evidence(
        _evidence(), "测试病", "variant", ["S2"], [], "儿童淋巴瘤分型"
    )
    assert [item["id"] for item in selected] == ["S2"]


def test_select_atlas_evidence_variant_falls_back_when_primary_missing():
    selected = disease_atlas.select_atlas_evidence(
        _evidence(), "测试病", "variant", ["S99"], [], "高级别浆液性癌"
    )
    assert [item["id"] for item in selected] == ["S1"]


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


def test_clean_generated_tree_nests_refinement_branch_under_existing_entity():
    payload = {
        "branches": [
            {
                "label": "基于ER/PR/HER2/Ki-67的经典分子分型",
                "detail": "",
                "pct": "",
                "children": [
                    {
                        "label": "管腔B型 (Luminal B)",
                        "detail": "",
                        "pct": "",
                        "children": [
                            {"label": "管腔B型 HER2阳性 (Luminal B HER2-positive)", "detail": "ER阳性，HER2阳性", "pct": "", "children": []},
                            {"label": "管腔B型 HER2阴性 (Luminal B HER2-negative)", "detail": "ER阳性，HER2阴性", "pct": "", "children": []},
                        ],
                    },
                    {"label": "HER2阳性型 (HER2-enriched)", "detail": "HER2阳性，ER阴性及PR阴性", "pct": "", "children": []},
                    {"label": "三阴性型 (Triple-Negative Breast Cancer, TNBC)", "detail": "ER、PR及HER2均为阴性", "pct": "", "children": []},
                ],
            },
            {
                "label": "三阴性乳腺癌(TNBC)进一步分子分型",
                "detail": "在TNBC基础上结合基因检测进一步分型",
                "pct": "",
                "children": [
                    {"label": "免疫调节型 (IM)", "detail": "", "pct": "", "children": []},
                    {"label": "基底样型1 (BL1)", "detail": "", "pct": "", "children": []},
                ],
            },
        ],
        "rootDetail": "",
        "notes": [],
    }
    tree, dropped = disease_atlas._clean_generated_tree(payload, [])
    assert dropped == []
    assert [item["label"] for item in tree["branches"]] == ["基于ER/PR/HER2/Ki-67的经典分子分型"]
    classic = tree["branches"][0]
    labels = [item["label"] for item in classic["children"]]
    assert "HER2阳性型 (HER2-enriched)" in labels
    assert "三阴性型 (Triple-Negative Breast Cancer, TNBC)" in labels
    luminal_b = next(item for item in classic["children"] if item["label"].startswith("管腔B型"))
    assert [item["label"] for item in luminal_b["children"]] == [
        "管腔B型 HER2阳性 (Luminal B HER2-positive)",
        "管腔B型 HER2阴性 (Luminal B HER2-negative)",
    ]
    tnbc = next(item for item in classic["children"] if item["label"].startswith("三阴性型"))
    assert [item["label"] for item in tnbc["children"]] == ["免疫调节型 (IM)", "基底样型1 (BL1)"]
    assert "进一步分型" in tnbc["detail"]
    assert all("进一步分子分型" not in item["label"] for item in classic["children"])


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
        calls.setdefault("rounds", []).append({"messages": messages, "kwargs": kwargs})
        if "第二步：资料校准与占比标注" in messages[0]["content"]:
            payload = _baseline_tree()
            payload["branches"][0]["children"][0]["pct"] = "70%-80%"
            payload["branches"][0]["children"][0]["sources"] = ["S1"]
            payload["branches"][0]["children"][1]["pct"] = "5%-10%"
            payload["branches"][0]["children"][1]["sources"] = ["S1"]
            payload["notes"] = ["占比口径：占上皮性卵巢癌"]
        else:
            payload = _baseline_tree()
        return SimpleNamespace(
            text=json.dumps(payload, ensure_ascii=False),
            provider="qwen",
            model="qwen3.7-plus",
            usage={"prompt_tokens": 100, "completion_tokens": 50, "reasoning_tokens": 20},
            latency_ms=1000,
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
    assert len(calls["rounds"]) == 2
    first, second = calls["rounds"]
    assert "第二步" not in first["messages"][0]["content"]
    assert "草稿：高级别浆液性癌 70%-80%" in first["messages"][1]["content"]
    assert first["kwargs"]["stage"] == "think"
    assert first["kwargs"]["thinking"] is True
    assert first["kwargs"]["thinking_budget"] == disease_atlas.ATLAS_THINKING_BUDGET
    assert first["kwargs"]["json_mode"] is True
    assert "第二步：资料校准与占比标注" in second["messages"][0]["content"]
    assert "草稿：高级别浆液性癌 70%-80%" in second["messages"][1]["content"]
    assert "原始资料：高级别浆液性癌约占70%~80%" in second["messages"][1]["content"]
    assert "高级别浆液性癌" in second["messages"][1]["content"]
    assert second["kwargs"]["thinking_budget"] == disease_atlas.ATLAS_ANNOTATION_THINKING_BUDGET
    assert result["ok"] is True
    assert result["tree"]["branches"][0]["children"][0]["pct"] == "70%-80%"
    assert result["tree"]["generator"] == "think"
    assert result["tree"]["atlas_version"] == disease_atlas.ATLAS_ALGORITHM_VERSION
    assert result["tree"]["model"] == "qwen3.7-plus"
    assert result["tree"]["source_ids"] == ["S1"]
    assert result["source_ids"] == ["S1"]
    assert result["used_source_annotation"] is True
    assert result["latency_ms"] == 2000


def test_generate_atlas_falls_back_to_full_baseline_if_annotation_simplifies(monkeypatch):
    sources = [{"id": "S1", "title": "来源", "url": "https://example.com/a", "kind": "web_search"}]
    full = _baseline_tree()
    simplified = {
        "branches": [{"label": "浆液性肿瘤", "pct": "", "detail": "", "sources": [], "children": []}],
        "rootDetail": "",
        "notes": [],
    }
    calls = {"n": 0}

    def fake_fetch(url):
        return {"ok": True, "title": "来源", "text": "高级别浆液性癌约占70%~80%，低级别浆液性癌约占5%~10%。"}

    def fake_chat(messages, **kwargs):
        calls["n"] += 1
        payload = full if calls["n"] == 1 else simplified
        return SimpleNamespace(
            text=json.dumps(payload, ensure_ascii=False),
            provider="qwen",
            model="qwen3.7-plus",
            usage={"prompt_tokens": 10, "completion_tokens": 5, "reasoning_tokens": 2},
            latency_ms=100,
        )

    monkeypatch.setattr(disease_atlas.disease_search, "_fetch_provided_source", fake_fetch)
    monkeypatch.setattr(disease_atlas.llm_client, "chat", fake_chat)
    result = disease_atlas.generate_disease_atlas(
        "卵巢癌", "overview", "总览分型", ["S1"], [], "草稿", sources
    )
    assert calls["n"] == 2
    assert result["tree"]["branches"][0]["children"][0]["label"] == "高级别浆液性癌"
    assert result["tree"]["branches"][0]["children"][0]["pct"] == ""
    assert result["used_source_annotation"] is False
    assert any("完整性校验" in note for note in result["tree"]["notes"])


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
