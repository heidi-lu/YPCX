# -*- coding: utf-8 -*-
"""药品申报 PDF 文本抽取的离线测试（不下载、不读网络）。"""
from __future__ import annotations

import drug_pdf_text


def test_extract_disease_background_basic():
    full = (
        "说明书用法用量\n每日一次\n"
        "所治疗疾病基本情况\n"
        "乳腺癌是女性最常见的恶性肿瘤之一，发病率约59/10万。\n"
        "其中约23.6%为HER2阳性。\n"
        "中国大陆首次上市时间\n2018-08\n"
    )
    result = drug_pdf_text.extract_disease_background(full)
    assert result is not None
    assert "乳腺癌" in result["section_text"]
    assert "23.6%" in result["section_text"]
    assert "中国大陆首次上市时间" not in result["section_text"]
    assert result["section_title"] == "所治疗疾病基本情况"


def test_extract_disease_background_handles_split_heading_and_fallback():
    first = "疾病基\n本情况\n这是前面没有「所治疗」标题的栏目：头痛、发热。\n是否已获批上市\n是"
    result = drug_pdf_text.extract_disease_background(first)
    assert result is not None
    assert "头痛、发热" in result["section_text"]
    assert "是否已获批上市" not in result["section_text"]
    assert drug_pdf_text.extract_disease_background("没有任何相关栏目") is None


def test_url_year_and_filename():
    url = "https://www.nhsa.gov.cn/attach/Ypsn2026/YPSN202600095/YPSN202600095.pdf"
    assert drug_pdf_text.url_year(url) == 2026
    assert drug_pdf_text.file_name_from_url(url) == "YPSN202600095.pdf"


def test_doc_matches_disease_terms():
    record = {"section_text": "急性缺血性脑卒中是神经功能障碍综合征。", "file_name": "x.pdf"}
    assert drug_pdf_text._doc_matches(record, ["脑卒中", "缺血性脑卒中"])
    assert not drug_pdf_text._doc_matches(record, ["乳腺癌"])


def test_old_template_without_section_extracts_only_disease_burden_passage():
    record = {
        "status": "no_section", "section_text": "",
        "pages": [(
            "2022年国家医保药品目录调整 申报材料\n药品名称：测试药\n申报时间：2022-07-12\n"
            "所治疗疾病对公共健康的影响描\n述\n"
            "EGPA全球发病率<4.2/百万，患病率约2-35/百万。\n"
            "符合“保基本”原则描述\nEGPA为罕见病，纳入医保后基金影响有限。\n"
            "临床管理难度描述\n治疗有明确依据。"
        )],
    }
    evidence = drug_pdf_text._record_evidence(record, ["EGPA"])
    assert evidence is not None
    assert evidence["kind"] == "legacy_passage"
    assert evidence["priority"] == 1
    assert evidence["text"].startswith("EGPA全球发病率")
    assert "患病率约2-35/百万" in evidence["text"]
    for excluded in ("申报材料", "申报时间", "符合“保基本”", "临床管理难度描述"):
        assert excluded not in evidence["text"]


def test_old_template_unrelated_disease_does_not_dump_full_document():
    record = {
        "status": "no_section", "section_text": "",
        "pages": ["封面提到糖尿病。\n所治疗疾病对公共健康的影响描述\n乳腺癌是恶性肿瘤。\n符合“保基本”原则描述\n政策说明。"],
    }
    assert drug_pdf_text._record_evidence(record, ["糖尿病"]) is None


def test_modern_section_keeps_original_multiple_diseases_and_stops_before_form_options():
    record = {
        "status": "ok",
        "section_text": "①儿童SEA患者数少。②EGPA为罕见病，患病率15.27/百万。③HES为罕见病。",
        "pages": ["x"],
    }
    evidence = drug_pdf_text._record_evidence(record, ["EGPA"])
    assert evidence is not None
    assert evidence["kind"] == "section"
    assert evidence["text"] == record["section_text"]
    result = drug_pdf_text.extract_disease_background(
        "所治疗疾病基本情况\n①儿童SEA。②EGPA为罕见病。③HES。\n1.2026年12月31日协议到期。"
    )
    assert "EGPA" in result["section_text"]
    assert "协议到期" not in result["section_text"]


def test_record_to_source_keeps_untruncated_field_text():
    evidence = {"text": "原文" * 5000}
    source = drug_pdf_text._record_to_source(
        {"url": "https://example.com/a.pdf", "drug_name": "测试药", "pages": []}, evidence
    )
    assert source["field_text"] == "原文" * 5000
    assert source["text"] == source["field_text"]


def test_modern_section_uses_parenthetical_abbreviation_and_never_dumps_full_document():
    record = {
        "status": "ok",
        "section_text": "①儿童SEA患者数少。②EGPA为罕见病。③HES为罕见病。",
        "pages": ["本瑞利珠单抗注射液\n儿童重度嗜酸粒细胞性哮喘（SEA）的治疗\n所治疗疾病基本情况"],
    }
    evidence = drug_pdf_text._record_evidence(record, ["哮喘"])
    assert evidence is not None
    assert evidence["kind"] == "section"
    assert evidence["text"] == record["section_text"]
    assert "申报材料" not in evidence["text"]


def test_modern_section_for_other_disease_does_not_fallback_to_full_text():
    record = {
        "status": "ok",
        "section_text": "慢性阻塞性肺疾病以持续气流受限为特征。",
        "pages": ["说明书适应症包含哮喘。\n" + "其他内容。" * 300],
    }
    assert drug_pdf_text._record_evidence(record, ["哮喘"]) is None


def test_pdf_source_must_be_authorized_by_drug_indication(monkeypatch):
    insulin = {
        "url": "https://example.com/insulin.pdf", "drug_name": "依柯胰岛素注射液", "file_name": "insulin.pdf",
        "status": "ok", "pages": [""], "section_text": "①胰岛素在糖尿病治疗中的地位不可替代。②糖尿病需个体化治疗。",
    }
    stroke = {
        "url": "https://example.com/stroke.pdf", "drug_name": "注射用尤瑞克林", "file_name": "stroke.pdf",
        "status": "ok", "pages": [""],
        "section_text": "急性缺血性脑卒中是多种心脑血管疾病（如高血压、糖尿病、高血脂等）的终末事件。",
    }
    insulin["pages"] = [insulin["section_text"]]
    stroke["pages"] = [stroke["section_text"]]
    monkeypatch.setattr(drug_pdf_text, "iter_cached_records", lambda: [stroke, insulin])
    monkeypatch.setattr(drug_pdf_text, "_candidate_drugs", lambda terms: [{
        "generic_name": "依柯胰岛素注射液", "urls": [], "year": 2026, "approval_date": "",
    }])
    sources, warnings = drug_pdf_text.find_drug_pdf_sources_for_disease("糖尿病")
    assert warnings == []
    assert [item["drug_name"] for item in sources] == ["依柯胰岛素注射液"]
    assert sources[0]["text"] == insulin["section_text"]
    # 药没获批治疗糖尿病，即使原文出现糖尿病也不能作为来源。
    assert all(item["drug_name"] != "注射用尤瑞克林" for item in sources)
