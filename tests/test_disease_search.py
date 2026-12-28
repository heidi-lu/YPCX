# -*- coding: utf-8 -*-
"""疾病在线检索的离线定向测试：不访问网络、不调用真实 LLM、不写库。"""
from __future__ import annotations

import json

import pytest

import disease_search
from disease_schema import HEADERS
from llm_client import LLMResult


def test_parse_links_extracts_and_dedupes():
    raw = "指南：https://example.com/a.pdf，备用 http://example.com/b\nhttps://example.com/a.pdf\nwww.example.org/x。"
    assert disease_search.parse_links(raw) == [
        "https://example.com/a.pdf",
        "http://example.com/b",
        "https://www.example.org/x",
    ]
    assert disease_search.parse_links("") == []
    assert disease_search.parse_links("   ") == []


def test_value_normalizers():
    assert disease_search._normalise_count("约 4570 万") == "4570万人"
    assert disease_search._normalise_count("1.2亿人") == "1.2亿人"
    assert disease_search._normalise_count("12,345 人") == "1.2345万人"
    assert disease_search._normalise_count("1.5万台", "全国手术量") == "1.5万台"
    assert disease_search._normalise_count("很多") == ""
    assert disease_search._normalise_volume("50万") == "50万人"
    assert disease_search._normalise_flag("是") == "是"
    assert disease_search._normalise_flag("未开展") == "否"
    assert disease_search._normalise_flag("不确定") == ""
    assert disease_search._normalise_multi("喘息,咳嗽；喘息、气促") == "喘息；咳嗽；气促"
    assert disease_search._coerce_citations(["S1", "S2、S9"], {"S1", "S2"}) == ["S1", "S2"]


def test_empty_name_and_invalid_links_rejected():
    with pytest.raises(ValueError):
        disease_search.run_disease_search("", None)
    with pytest.raises(ValueError):
        disease_search.run_disease_search("哮喘", "这里没有链接")


def test_no_sources_raises_clear_error(monkeypatch):
    monkeypatch.setattr(disease_search, "_collect_configured_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_provided_sources", lambda links: ([], []))
    monkeypatch.setattr(disease_search, "_collect_drug_pdf_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_encyclopedia_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_search_web_sources", lambda name, existing: ([], []))
    with pytest.raises(disease_search.DiseaseSearchError):
        disease_search.run_disease_search("哮喘", None)


def test_run_disease_search_structures_fields_and_citations(monkeypatch):
    sources = [
        {
            "kind": "user_link", "title": "测试指南", "url": "https://example.com/guide.pdf",
            "site_name": "example.com", "date": "", "text": "哮喘是一种慢性气道炎症性疾病。患病率 3.2%，统计年份 2024。",
        },
        {
            "kind": "web_search", "title": "科普页面", "url": "https://example.com/news",
            "site_name": "example.com", "date": "2024-01-01", "text": "哮喘常见症状为喘息、气促。",
        },
    ]
    monkeypatch.setattr(disease_search, "_collect_configured_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_provided_sources", lambda links: (sources, []))
    monkeypatch.setattr(disease_search, "_collect_drug_pdf_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_encyclopedia_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_search_web_sources", lambda name, existing: ([], []))
    captured = {}

    def fake_chat(messages, **kwargs):
        if kwargs.get("stage") == "disease_search":
            captured["messages"] = messages
            captured["kwargs"] = kwargs
        payload = {
            "fields": {
                "疾病名称": "支气管哮喘",
                "疾病别名": "支气管哮喘,哮喘",
                "疾病简介": "哮喘是一种慢性气道炎症性疾病。",
                "疾病症状": "喘息、气促",
                "确诊所需设备/检查": "肺功能检查；支气管激发试验",
                "优先就诊医院类型": "三级综合医院；呼吸专科医院",
                "分型占比": "T2高表达 70%；T2低表达 30%",
                "主要治疗方式": "手术；化疗",
                "治疗方案": "早期以手术为主；晚期以全身治疗为主。",
                "治疗手术名称": "肺叶切除术",
                "患病率": "3.2%",
                "统计年份": "2024",
                "全国患病人数": "1.2亿人",
                "是否存在特定机构开展": "有",
                "疾病ID": "不该由模型填写",
            },
            "field_sources": {
                "疾病简介": ["S1", "S99"],
                "疾病症状": "S2",
                "患病率": ["S1"],
            },
            "epidemiology": [
                {
                    "患病率": "3.2%", "年发病率": "1.1%", "全国发病人数": "",
                    "全国患病人数": "1.2亿人", "全国手术量": "", "全国住院人数": "",
                    "全国就诊率": "", "诊断率": "", "预估全国年就诊患者量": "", "患者量": "",
                    "统计年份": "2024", "统计口径": "中国；年龄标化", "source_ids": ["S1"],
                },
                {
                    "患病率": "2.5%", "年发病率": "", "全国发病人数": "",
                    "全国患病人数": "1亿人", "全国手术量": "", "全国住院人数": "",
                    "全国就诊率": "", "诊断率": "", "预估全国年就诊患者量": "", "患者量": "",
                    "统计年份": "2019", "统计口径": "中国", "source_ids": ["S2"],
                },
            ],
            "field_variants": {
                "分型占比": [
                    {"text": "T2高表达 70%；T2低表达 30%", "sources": ["S1"]},
                    {"text": "过敏性哮喘约80%；非过敏性约20%", "sources": ["S2"]},
                ],
                "疾病症状": [
                    {"text": "喘息、气促", "sources": ["S1"]},
                    {"text": "喘息，气促", "sources": ["S2"]},
                ],
            },
            "used_sources": ["S1", "S2"],
        }
        return LLMResult(text=json.dumps(payload, ensure_ascii=False), provider="deepseek", model="test-model")

    monkeypatch.setattr(disease_search.llm_client, "chat", fake_chat)

    result = disease_search.run_disease_search("哮喘", "https://example.com/guide.pdf")

    assert captured["kwargs"]["stage"] == "disease_search"
    assert result["query"] == "哮喘"
    assert result["disease_name"] == "支气管哮喘"
    assert list(result["fields"]) == HEADERS
    assert len(result["fields"]) == len(HEADERS)
    assert "ICD-11编码" not in result["fields"]
    assert result["fields"]["疾病别名"] == "支气管哮喘；哮喘"
    assert result["fields"]["疾病症状"] == "喘息；气促"
    assert result["fields"]["确诊所需设备/检查"] == "肺功能检查；支气管激发试验"
    assert result["fields"]["优先就诊医院类型"] == "三级综合医院；呼吸专科医院"
    assert result["fields"]["分型占比"] == "T2高表达 70%；T2低表达 30%\n过敏性哮喘约80%；非过敏性约20%"
    assert "【S" not in result["fields"]["分型占比"]
    assert result["field_sources"]["分型占比"] == ["S1", "S2"]
    assert list(result["field_variants"]) == ["分型占比"]
    assert result["fields"]["全国患病人数"] == "1.2亿人"
    assert result["fields"]["统计口径"] == "中国；年龄标化"
    assert result["fields"]["是否存在特定机构开展"] == "是"
    # 系统字段不能被模型覆盖；来源自动取模型引用最多的主来源
    assert result["fields"]["疾病ID"] == ""
    assert "来源名称" not in result["fields"]
    assert "来源URL" not in result["fields"]
    assert result["fields"]["主要治疗方式"] == "手术；化疗"
    assert result["fields"]["治疗方案"] == "早期以手术为主；晚期以全身治疗为主。"
    assert result["fields"]["治疗手术名称"] == "肺叶切除术"
    assert result["fields"]["审核状态"] == ""
    assert result["fields"]["疾病编码"] == "J45.900"
    assert result["code_match"]["name"] == "哮喘"
    assert result["field_sources"]["患病率"] == ["S1"]
    assert result["field_sources"]["疾病简介"] == ["S1"]
    assert result["field_sources"]["疾病症状"] == ["S2"]
    assert [len(result["epidemiology"]), result["epidemiology"][0]["统计年份"], result["epidemiology"][1]["统计年份"]] == [2, "2024", "2019"]
    assert result["epidemiology"][0]["source_ids"] == ["S1"]
    assert result["epidemiology"][1]["全国患病人数"] == "1亿人"
    assert [item["kind"] for item in result["sources"]] == ["user_link", "web_search"]
    assert all(item["used"] for item in result["sources"])
    assert all(len(item["content_hash"]) == 64 for item in result["sources"])
    assert result["filled_count"] == sum(1 for value in result["fields"].values() if value not in ("", None))
    assert result["warnings"] == []


def test_completeness_audit_fills_only_sourced_field_updates(monkeypatch):
    from disease_schema import HEADERS

    source = {
        "kind": "user_link", "title": "测试指南", "url": "https://example.com/guide.pdf",
        "site_name": "example.com", "date": "", "text": "哮喘患者应长期规范用药并定期复诊。",
    }
    monkeypatch.setattr(disease_search, "_collect_configured_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_provided_sources", lambda links: ([source], []))
    monkeypatch.setattr(disease_search, "_collect_drug_pdf_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_encyclopedia_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_search_web_sources", lambda name, existing: ([], []))
    calls = []

    def fake_chat(messages, **kwargs):
        calls.append(kwargs.get("stage"))
        if kwargs.get("stage") == "disease_search_audit":
            payload = {
                "field_updates": {
                    "治疗方案": "长期规范用药并定期复诊",
                    "疾病分期": "无来源编号的分期不能采纳",
                },
                "field_sources": {"治疗方案": ["S1"], "疾病分期": ["S99"]},
                "notes": ["复核补充治疗方案"],
            }
        else:
            payload = {
                "fields": {"疾病名称": "哮喘", "疾病简介": "哮喘是慢性气道疾病。", "治疗方案": "规范用药"},
                "field_sources": {"疾病简介": ["S1"], "治疗方案": ["S1"]},
                "field_variants": {},
                "epidemiology": [],
                "used_sources": ["S1"],
            }
        return LLMResult(text=json.dumps(payload, ensure_ascii=False), provider="deepseek", model="test-model")

    monkeypatch.setattr(disease_search.llm_client, "chat", fake_chat)
    result = disease_search.run_disease_search("哮喘")

    assert calls == ["disease_search", "disease_search_audit"]
    assert result["fields"]["治疗方案"] == "长期规范用药并定期复诊"
    assert result["field_sources"]["治疗方案"] == ["S1"]
    assert result["fields"]["疾病分期"] == ""
    assert "疾病分期" not in result["field_sources"]
    assert result["completeness_audit"]["ran"] is True
    assert result["completeness_audit"]["fields_updated"] == ["治疗方案"]
    assert result["completeness_audit"]["notes"] == ["复核补充治疗方案"]
    assert list(result["fields"]) == HEADERS


def test_guideline_excerpt_requires_strong_match_unless_title_matches():
    pages = ("不相关页", "哮喘是常见病，哮喘需诊断和长期治疗。", "哮喘需要随访，哮喘可控制。", "哮喘需要规范用药，哮喘可长期控制。")
    assert disease_search._guideline_excerpt("哮喘", pages, 4000) != ""
    assert disease_search._guideline_excerpt("不存在的病名", pages, 4000) == ""
    # 仅顺带提一句的病名：页数和每页重复次数都达不到阈值，不采用
    incidental = ("这里只提到一次哮喘。", "其他内容。", "其他内容。")
    assert disease_search._guideline_excerpt("哮喘", incidental, 4000) == ""
    assert disease_search._guideline_excerpt("哮喘", incidental, 4000, title_matched=True) != ""


def test_drug_pdf_info_fields_are_filled_from_pdf_sources(monkeypatch):
    source = {
        "kind": "drug_pdf",
        "title": "药品申报PDF：测试药（test.pdf）",
        "url": "https://example.com/test.pdf",
        "site_name": "nhsa.gov.cn / 药品申报资料",
        "date": "2026",
        "file_name": "test.pdf",
        "drug_name": "测试药",
        "section_page": 2,
        "text": "测试疾病基本情况原文。",
    }
    monkeypatch.setattr(disease_search, "_collect_configured_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_provided_sources", lambda links: ([], []))
    monkeypatch.setattr(disease_search, "_collect_drug_pdf_sources", lambda name: ([source], []))
    monkeypatch.setattr(disease_search, "_collect_encyclopedia_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_search_web_sources", lambda name, existing: ([], []))

    def fake_chat(messages, **kwargs):
        return LLMResult(
            text=json.dumps({"fields": {"疾病名称": "测试病"}, "used_sources": ["S1"]}, ensure_ascii=False),
            provider="deepseek", model="test-model",
        )

    monkeypatch.setattr(disease_search.llm_client, "chat", fake_chat)
    result = disease_search.run_disease_search("测试病")

    assert len(result["fields"]) == len(HEADERS)
    assert result["fields"]["药品申报信息中提及疾病信息1"] == "测试疾病基本情况原文。"
    assert result["fields"]["药品申报信息中提及疾病信息2"] == ""


def test_treatment_drugs_from_local_table_are_appended_and_deduped(monkeypatch):
    from types import SimpleNamespace
    import db
    import models
    import disease_search

    rows = [
        SimpleNamespace(
            id=1, generic_name="美泊利珠单抗注射液", indication_short="血管炎",
            indication_subtype="嗜酸性肉芽肿性多血管炎", indication_full="用于成人EGPA。",
        ),
        SimpleNamespace(
            id=2, generic_name="本瑞利珠单抗注射液", indication_short="血管炎",
            indication_subtype="嗜酸性肉芽肿性多血管炎", indication_full="用于成人EGPA的治疗。",
        ),
        SimpleNamespace(
            id=3, generic_name="无关药片", indication_short="其他",
            indication_subtype="其他", indication_full="无关内容",
        ),
    ]

    class FakeQuery:
        def filter(self, *args, **kwargs):
            return self

        def order_by(self, *args, **kwargs):
            return self

        def all(self):
            return rows

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def query(self, *args, **kwargs):
            return FakeQuery()

    monkeypatch.setattr(db, "SessionLocal", lambda: FakeSession())
    fields = {"治疗药品名称": "糖皮质激素；美泊利珠单抗"}
    added = disease_search._supplement_treatment_drugs("EGPA", fields)
    assert added == ["本瑞利珠单抗注射液"]
    assert fields["治疗药品名称"] == "糖皮质激素；美泊利珠单抗；本瑞利珠单抗注射液"

    empty = {}
    added = disease_search._supplement_treatment_drugs("EGPA", empty)
    assert added == ["美泊利珠单抗注射液", "本瑞利珠单抗注射液"]


def test_drug_pdf_info_prefers_untruncated_field_text(monkeypatch):
    import disease_search

    source = {
        "kind": "drug_pdf", "title": "药品申报PDF：测试药（a.pdf）",
        "url": "https://example.com/a.pdf", "site_name": "", "date": "",
        "text": "原文前段", "field_text": "原文前段" + "原文后段" * 3000,
    }
    monkeypatch.setattr(disease_search, "_collect_configured_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_provided_sources", lambda links: ([], []))
    monkeypatch.setattr(disease_search, "_collect_drug_pdf_sources", lambda name: ([source], []))
    monkeypatch.setattr(disease_search, "_collect_encyclopedia_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_search_web_sources", lambda name, existing: ([], []))
    monkeypatch.setattr(disease_search.llm_client, "chat", lambda *a, **k: LLMResult(
        text=json.dumps({"fields": {"疾病名称": "测试病"}}, ensure_ascii=False),
        provider="deepseek", model="test-model",
    ))
    monkeypatch.setattr(disease_search, "_supplement_treatment_drugs", lambda name, fields: [])
    result = disease_search.run_disease_search("测试病")
    assert result["fields"]["药品申报信息中提及疾病信息1"] == source["field_text"]
    assert result["fields"]["药品申报信息中提及疾病信息3"] == ""
    assert result["field_sources"]["药品申报信息中提及疾病信息1"] == ["S1"]
    assert result["sources"][0]["kind"] == "drug_pdf"


def test_disease_prompt_rejects_risk_group_as_disease_type():
    messages = disease_search._build_messages("慢性阻塞性肺疾病", [])
    prompt = messages[-1]["content"]
    assert "GOLD ABE 评估分组" in prompt
    assert "不是疾病分型，也不是疾病分期" in prompt
    assert "GOLD 1～4 级气流受限严重度属于“疾病分期”" in prompt


def test_guidelines_are_registered_in_guideline_library_not_disease_sources():
    import disease_sources
    import guideline_library

    guideline_ids = {guideline["id"] for guideline in guideline_library.GUIDELINES}
    source_ids = {source["id"] for source in disease_sources.DISEASE_SOURCES}
    assert "china_lymphoma_guideline_2026" in guideline_ids
    assert "caca_breast_cancer_guideline_2027" in guideline_ids
    assert guideline_ids.isdisjoint(source_ids)
    assert all(guideline["kind"] == "official_guideline" for guideline in guideline_library.GUIDELINES)
    assert all(source["kind"] != "official_guideline" for source in disease_sources.DISEASE_SOURCES)


def test_field_variants_keep_optional_title():
    variants = disease_search._normalise_field_variants(
        {
            "疾病分型": [
                {"title": "病理学分型", "text": "非浸润性癌；浸润性癌", "sources": ["S1"]},
                {"title": "分子分型", "text": "管腔A型；三阴性", "sources": ["S2"]},
            ]
        },
        {"S1", "S2"},
    )
    assert [item["title"] for item in variants["疾病分型"]] == ["病理学分型", "分子分型"]
    assert all(item["text"] and item["sources"] for item in variants["疾病分型"])


def test_disease_prompt_mentions_patient_journey_and_classification_titles():
    prompt = disease_search._build_messages("乳腺癌", [])[-1]["content"]
    assert "患者就诊旅程" in prompt
    assert "优先就诊医院类型" in prompt
    assert "特定机构说明/备注" in prompt
    assert "每个版本必须带 title 字段" in prompt
    assert "按常见能力层级推断" in prompt
    assert "乡镇卫生院/社区完成" in prompt


def test_patient_journey_header_replaces_removed_visit_reason_fields():
    from disease_schema import FIELD_ATTRS
    import models

    assert "患者就诊旅程" in HEADERS
    assert "患者分层就诊原因" not in HEADERS
    assert "患者分层就诊原因来源" not in HEADERS
    assert FIELD_ATTRS["患者就诊旅程"] == "patient_journey"
    assert hasattr(models.Disease, "patient_journey")


def test_generate_disease_atlases_from_classification_variants(monkeypatch):
    captured = {}

    def fake_chat(messages, **kwargs):
        captured["stage"] = kwargs.get("stage")
        payload = {
            "atlases": [
                {
                    "variant_index": 0,
                    "title": "病理学分型",
                    "branches": [
                        {
                            "label": "非浸润性癌",
                            "detail": "属早期，预后较好",
                            "children": [{"label": "导管内癌", "detail": ""}],
                        },
                        {"label": "浸润性癌", "detail": "", "children": []},
                    ],
                }
            ]
        }
        return LLMResult(text=json.dumps(payload, ensure_ascii=False), provider="deepseek", model="test-model")

    monkeypatch.setattr(disease_search.llm_client, "chat", fake_chat)
    fields = {"疾病名称": "乳腺癌", "疾病分型": "非浸润性癌；浸润性癌"}
    field_variants = {
        "疾病分型": [
            {"title": "病理学分型", "text": "非浸润性癌（属早期，预后较好）；浸润性癌", "sources": ["S1"]},
            {"title": "分子分型", "text": "管腔A型；三阴性", "sources": ["S2"]},
        ]
    }
    atlases = disease_search._generate_disease_atlases(
        "乳腺癌", fields, field_variants, {"疾病分型": ["S1", "S2"]},
    )
    assert captured["stage"] == "disease_atlas"
    assert len(atlases) == 1
    atlas = atlases[0]
    assert atlas["mode"] == "variant"
    assert atlas["variant_index"] == 0
    assert atlas["title"] == "病理学分型"
    assert atlas["sources"] == ["S1"]
    assert atlas["branches"][0]["label"] == "非浸润性癌"
    assert atlas["branches"][0]["children"][0]["label"] == "导管内癌"


def test_generate_disease_atlases_single_classification(monkeypatch):
    def fake_chat(messages, **kwargs):
        payload = {
            "atlases": [
                {"variant_index": 0, "branches": [{"label": "A型", "detail": "", "children": []}]}
            ]
        }
        return LLMResult(text=json.dumps(payload, ensure_ascii=False), provider="deepseek", model="test-model")

    monkeypatch.setattr(disease_search.llm_client, "chat", fake_chat)
    atlases = disease_search._generate_disease_atlases(
        "测试病", {"疾病分型": "A型；B型"}, {}, {"疾病分型": ["S1"]},
    )
    assert len(atlases) == 1
    assert atlases[0]["mode"] == "single"
    assert atlases[0]["variant_index"] == 0
    assert atlases[0]["sources"] == ["S1"]


def test_run_disease_search_returns_generated_disease_atlases(monkeypatch):
    sources = [
        {
            "kind": "web_search", "title": "资料一", "url": "https://example.com/1",
            "site_name": "example.com", "date": "", "text": "测试病有 A 型和 B 型。",
        },
        {
            "kind": "web_search", "title": "资料二", "url": "https://example.com/2",
            "site_name": "example.com", "date": "", "text": "测试病也可分为 C 型。",
        },
    ]
    monkeypatch.setattr(disease_search, "_collect_configured_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_provided_sources", lambda links: (sources, []))
    monkeypatch.setattr(disease_search, "_collect_drug_pdf_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_collect_encyclopedia_sources", lambda name: ([], []))
    monkeypatch.setattr(disease_search, "_search_web_sources", lambda name, existing: ([], []))
    calls = []

    def fake_chat(messages, **kwargs):
        stage = kwargs.get("stage")
        calls.append(stage)
        if stage == "disease_search":
            payload = {
                "fields": {"疾病名称": "测试病", "疾病分型": "A型；B型", "疾病简介": "测试病简介。"},
                "field_sources": {"疾病分型": ["S1"], "疾病简介": ["S1"]},
                "field_variants": {
                    "疾病分型": [
                        {"title": "测试分型", "text": "A型", "sources": ["S1"]},
                        {"title": "测试分型", "text": "B型", "sources": ["S2"]},
                    ]
                },
                "epidemiology": [],
                "used_sources": ["S1", "S2"],
            }
        elif stage == "disease_search_audit":
            payload = {"field_updates": {}, "field_sources": {}, "notes": []}
        elif stage == "disease_atlas":
            payload = {
                "atlases": [
                    {"variant_index": 0, "branches": [{"label": "A型", "detail": "", "children": []}]},
                    {"variant_index": 1, "branches": [{"label": "B型", "detail": "", "children": []}]},
                ]
            }
        else:
            raise AssertionError(stage)
        return LLMResult(text=json.dumps(payload, ensure_ascii=False), provider="deepseek", model="test-model")

    monkeypatch.setattr(disease_search.llm_client, "chat", fake_chat)
    result = disease_search.run_disease_search("测试病")
    assert calls == ["disease_search", "disease_search_audit", "disease_atlas"]
    assert len(result["disease_atlases"]) == 2
    assert result["disease_atlases"][0]["mode"] == "variant"
    assert result["disease_atlases"][1]["branches"][0]["label"] == "B型"
