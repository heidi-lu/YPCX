"""Offline smoke tests. No LLM, network, or live GitHub calls."""

import pytest
from fastapi.testclient import TestClient

import main
from agent import (
    _clean_brand_name,
    _is_chinese_brand,
    _regex_dosage_fields,
    _split_numbered_indications,
    _strength_from_text,
)
from build_dict import DEFAULT_CATALOG_DIR, normalize_execution_date, parse_execution
from models import Drug


@pytest.fixture(scope="module")
def client():
    import auth
    from db import SessionLocal
    from models import AuditLog, User, UserSession

    username = "pytest_admin"
    password = "pytest-pass-123"

    def cleanup():
        with SessionLocal() as s:
            ids = [u.id for u in s.query(User).filter(User.username == username).all()]
            if ids:
                s.query(UserSession).filter(UserSession.user_id.in_(ids)).delete(synchronize_session=False)
            s.query(User).filter(User.username == username).delete(synchronize_session=False)
            s.query(AuditLog).filter(AuditLog.username == username).delete(synchronize_session=False)
            s.commit()

    cleanup()
    with TestClient(main.app) as test_client:
        with SessionLocal() as s:
            auth.create_user(
                s, username, password, "admin", must_change_password=False,
            )
        login = test_client.post("/auth/login", json={"username": username, "password": password})
        assert login.status_code == 200, login.text
        test_client.headers.update({"X-CSRF-Token": login.json()["csrf_token"]})
        yield test_client
    cleanup()


def test_drugs_endpoint(client):
    response = client.get("/drugs")
    assert response.status_code == 200
    assert isinstance(response.json(), list)


def test_normalize_dosage_form():
    assert main._normalize_dosage_form("注射液") == "注射剂"
    assert main._normalize_dosage_form("片剂") == "片剂"
    assert main._normalize_dosage_form("胶囊") == "胶囊"
    assert main._normalize_dosage_form("装置") == "植入剂"
    assert main._normalize_dosage_form("") == ""


def test_match_nhi_exact(monkeypatch):
    monkeypatch.setattr(
        main,
        "NHI_DICT",
        {"测试药|片剂": {"first_year": "2020", "restriction_timeline": {}}},
    )
    assert main._match_nhi("测试药", "片剂")["first_year"] == "2020"


def test_derive_insurance_year():
    nhi = {
        "restriction_timeline": {
            "2022": "限测试适应症",
            "2023": "无限制",
        }
    }
    assert main._derive_insurance_year(nhi, "测试适应症", "2020年") == "2022"


def test_flatten_keeps_dosage():
    data = {
        "generic_name": "PYTEST_UNIQUE_DRUG",
        "drug_type": "测试类型",
        "fetch_time": "2026-11-21",
        "products": [
            {
                "generic_name": "PYTEST_UNIQUE_DRUG",
                "brand_name": "测试品牌",
                "manufacturer": "测试厂家",
                "origin_type": "仿制",
                "dosage_form": "片剂",
                "china_approval_date": "2020年1月",
                "indications": [
                    {
                        "indication_short": "测试适应症",
                        "approval_date": "2020年1月",
                        "indication_full": "测试适应症说明书",
                        "dosage": "每次1片，每日一次",
                    }
                ],
            }
        ],
    }
    rows = main.flatten_to_rows(data)
    assert len(rows) == 1
    assert rows[0]["indication_short"] == "测试适应症"
    assert rows[0]["dosage"] == "每次1片，每日一次"
    assert rows[0]["indication_approval_date"] == "2020年1月"


def test_ppt_brand_skips_reference_drug():
    from skill_vision_parser import _extract_brand_from_text

    text = (
        "通用名/商品名菲诺利单抗注射液/安佑平英文名Finotonlimab注册规格100mg"
        "参照药品建议：西妥昔单抗（爱必妥®）"
    )
    assert _extract_brand_from_text(text) == "安佑平"

    text2 = "商品名：安佑平；参照药品：西妥昔单抗（爱必妥®）"
    assert _extract_brand_from_text(text2) == "安佑平"


def test_abbreviations_come_from_disease_dictionary():
    import json

    from disease_terms import ABBREVIATIONS

    raw = json.load(open("medical_aliases.json", encoding="utf-8"))
    assert raw["非小细胞肺癌"]["abbreviations"] == ["NSCLC"]
    assert ABBREVIATIONS["NSCLC"] == "非小细胞肺癌"
    assert ABBREVIATIONS["COPD"] == "慢性阻塞性肺疾病"
    assert ABBREVIATIONS["gMG"] == "重症肌无力"


def test_disease_coverage_keeps_sclc_and_nsclc_separate():
    from agent import _disease_covered

    assert not _disease_covered("小细胞肺癌", [{"indication_full": "非小细胞肺癌"}])
    assert _disease_covered("非小细胞肺癌", [{"indication_full": "非小细胞肺癌"}])


def test_nhsa_name_variants_collapse_repeated_antibody_suffix():
    from nhsa_crawler import _name_variants

    variants = _name_variants("艾帕洛利单抗托沃瑞利单抗")
    assert "艾帕洛利托沃瑞利单抗" in variants


def test_execution_date_preferred_over_year_column():
    row = ["2022", "2023年3月1日"]
    col_idx = {"year_direct": 0, "exec_time": 1}
    assert parse_execution(row, col_idx) == ("2023", "2023年3月1日", "执行时间")
    assert normalize_execution_date("2023-03-01") == "2023年3月1日"


def test_edition_map_uses_national_execution_year():
    """目录版本年 != 进医保年：2019 版 2020-01-01 施行，2026 版 2027-01-01 施行。"""
    from build_dict import EDITION_MAP

    assert EDITION_MAP[2017] == ("2017", "2017年", "2017")
    assert EDITION_MAP[2019] == ("2020", "2020年1月1日", "2019")
    assert EDITION_MAP[2020] == ("2021", "2021年3月1日", "2020")
    assert EDITION_MAP[2026] == ("2027", "2027年1月1日", "2026")
    assert EDITION_MAP[2000] == ("2000", "2000年5月25日", "2000")
    assert EDITION_MAP[2004] == ("2004", "2004年", "2004")
    assert EDITION_MAP[2009] == ("2009", "2009年12月", "2009")
    assert len(EDITION_MAP) == 12


def test_pre2017_catalog_columns_and_execution_rules():
    from build_dict import execution_for_record, normalize_old_west_forms, sheet_catalog_type

    assert sheet_catalog_type("中药部分") == "基本医保"
    assert execution_for_record({"edition": 2009, "insurance_category": "甲"}) == (
        "2009", "2009年12月", "2009"
    )
    assert execution_for_record({"edition": 2009, "insurance_category": "乙"}) == (
        "2010", "2010年", "2009"
    )
    alias = {"片剂": "口服常释剂型", "胶囊剂": "口服常释剂型", "颗粒剂": "颗粒剂"}
    assert normalize_old_west_forms("片剂、胶囊剂", alias) == ["口服常释剂型"]
    assert normalize_old_west_forms("片剂、胶囊剂、颗粒剂", alias) == ["口服常释剂型", "颗粒剂"]
    # 原文断词残片不猜，保持原样。
    assert normalize_old_west_forms("缓释片、剂", alias) == ["缓释片、剂"]


def test_catalog_sheet_name_is_prefix_matched():
    from build_dict import sheet_catalog_type

    assert sheet_catalog_type("西药部分") == "基本医保"
    assert sheet_catalog_type("西药") == "基本医保"
    assert sheet_catalog_type("中成药") == "基本医保"
    assert sheet_catalog_type("协议期内谈判药品部分") == "基本医保"
    assert sheet_catalog_type("竞价药品") == "基本医保"
    assert sheet_catalog_type("商业健康保险创新药品目录") == "商业健康保险创新药"
    # 2019 版里这些 sheet 也带「药品名称」列，但都不是目录数据
    assert sheet_catalog_type("凡例") == ""
    assert sheet_catalog_type("97种谈判成功药品名单") == ""
    assert sheet_catalog_type("凡例附表2-复方OTC制剂品种") == ""


def test_infer_dosage_form_from_drug_name():
    from build_dict import infer_dosage_form

    assert infer_dosage_form("注射用维拉苷酶β") == "注射剂"
    assert infer_dosage_form("富马酸伏诺拉生片") == "片剂"
    assert infer_dosage_form("丁细牙痛胶囊") == "胶囊剂"
    assert infer_dosage_form("人凝血因子IX") == ""


def test_drug_class_takes_first_segment():
    from build_dict import primary_drug_class

    assert primary_drug_class("口腔科制剂") == "口腔科制剂"
    assert primary_drug_class("消化道和代谢方面的药物/其他消化道及代谢用药/酶类") == "消化道和代谢方面的药物"


def test_split_name_form_moves_paren_forms_into_dosage_form():
    """金莲花片（胶囊、颗粒…）→ 名字保留「片」，剂型 = 片 + 括号里的全部剂型。"""
    from build_dict import split_name_form

    assert split_name_form("金莲花片（胶囊、颗粒、口服液、软胶囊）", "") == (
        "金莲花片", "片、胶囊、颗粒、口服液、软胶囊")
    # 已有剂型列时，用它当「自带剂型」
    assert split_name_form("金莲花片（胶囊、颗粒）", "片剂") == ("金莲花片", "片剂、胶囊、颗粒")


def test_split_name_form_keeps_non_form_parens():
    """括号不是剂型（曾用名、规格、表达系统）时，名字和剂型都不动。"""
    from build_dict import split_name_form

    assert split_name_form("埃索美拉唑（艾司奥美拉唑）", "口服常释剂型") == (
        "埃索美拉唑（艾司奥美拉唑）", "口服常释剂型")
    assert split_name_form("重组人促红素-β（CHO细胞）", "注射剂") == (
        "重组人促红素-β（CHO细胞）", "注射剂")
    assert split_name_form("复方氨基酸（18AA、18AA-Ⅰ）", "注射剂") == (
        "复方氨基酸（18AA、18AA-Ⅰ）", "注射剂")


def test_cross_form_match_hits_same_drug_other_form():
    """补入旧目录后，金莲花胶囊优先命中 2004 年独立条目；剂型仍覆盖胶囊和片。"""
    entry = main._match_nhi("金莲花胶囊", "胶囊")
    assert entry is not None
    assert entry["generic_name"] == "金莲花胶囊"
    assert entry["first_year"] == "2004"
    assert "胶囊" in entry["dosage_form"]
    assert "片" in entry["dosage_form"]
    # 不带历史单独名称、仅用基础名查询时，仍保留跨剂型兜底。
    base = main._match_nhi("金莲花", "胶囊")
    assert base is not None and "胶囊" in base["dosage_form"]


def test_dictionary_has_no_split_metadata():
    """剂型里已含全部剂型，split_to 元数据（及拆分表）已移除。"""
    assert not any("split_to" in v for v in main.NHI_DICT.values())


def test_enumeration_name_merges_forms():
    """顿号并写名：主名 + 主名+剂型 → 主名，剂型合并。"""
    from build_dict import split_name_form

    assert split_name_form("云南白药、云南白药片(胶囊)", "") == ("云南白药", "片、胶囊")
    assert split_name_form("八宝丹、八宝丹胶囊", "") == ("八宝丹", "胶囊")
    assert split_name_form("一捻金、一捻金胶囊", "") == ("一捻金", "胶囊")
    # 第一段自带剂型、后面是另一种剂型时，主名去掉末尾剂型词
    assert split_name_form("消癌平丸、消癌平颗粒(通关藤颗粒)、消癌平片(通关藤片)", "") == ("消癌平", "丸、颗粒、片")


def test_no_newline_concat_uses_dosage_form_to_decide():
    """没有换行的拼接名：剂型不同→拆开；剂型相同→收成主名。"""
    from build_dict import split_concat_names

    vocab = {"二甲双胍", "二甲双胍II", "补液盐I", "补液盐II"}
    forms = {"二甲双胍": "口服常释剂型", "二甲双胍II": "缓释控释剂型",
             "补液盐I": "口服散剂", "补液盐II": "口服散剂"}
    assert split_concat_names("二甲双胍二甲双胍Ⅱ", vocab, forms) == ["二甲双胍", "二甲双胍II"]
    assert split_concat_names("补液盐I补液盐II", vocab, forms) == ["补液盐I"]
    # 词表查不到剂型就不动
    assert split_concat_names("二甲双胍二甲双胍Ⅱ", vocab, {}) == ["二甲双胍二甲双胍Ⅱ"]


def test_cde_name_guard_rejects_other_drug():
    """CDE 检索到别家的药时不能当成自己的说明书。"""
    from cde_source import _name_matches

    assert _name_matches("利妥昔单抗", "利妥昔单抗注射液")
    assert _name_matches("利妥昔单抗注射液", "利妥昔单抗注射液")
    assert not _name_matches("利妥昔单抗", "司普奇拜单抗注射液")
    assert not _name_matches("利妥昔单抗", "帕博利珠单抗注射液")


def test_flatten_exposes_manual_url():
    """说明书链接是产品级字段，要原样带到每一行。"""
    url = "https://www.cde.org.cn/main/xxgk/postmarketpage?acceptidCODE=9c76aed570d20e6338b6c82c89df2877"
    data = {
        "generic_name": "利妥昔单抗注射液",
        "drug_type": "生物药",
        "products": [{
            "generic_name": "利妥昔单抗注射液", "brand_name": "汉利康",
            "manufacturer": "上海复宏汉霖生物制药有限公司", "origin_type": "原研",
            "dosage_form": "注射剂", "china_approval_date": "2020年", "manual_url": url,
            "indications": [{"indication_short": "非霍奇金淋巴瘤", "approval_date": "2020年"}],
        }],
    }
    rows = main.flatten_to_rows(data)
    assert rows and rows[0]["manual_url"] == url


def test_clean_drug_name_strips_junk_but_keeps_legal_names():
    """入口清洗：去掉尾巴横杠/标点，但不能洗坏合名字（中/长链、α2b、5%）。"""
    assert main.clean_drug_name("利妥昔单抗-") == "利妥昔单抗"
    assert main.clean_drug_name("利妥昔单抗。") == "利妥昔单抗"
    assert main.clean_drug_name("利妥昔单抗（") == "利妥昔单抗"
    assert main.clean_drug_name("利妥昔单抗（）") == "利妥昔单抗"
    assert main.clean_drug_name("利妥昔单抗(美罗华)") == "利妥昔单抗(美罗华)"
    assert main.clean_drug_name("重组人白介素-2") == "重组人白介素-2"
    assert main.clean_drug_name("中/长链脂肪乳") == "中/长链脂肪乳"
    assert main.clean_drug_name("重组人干扰素α2b") == "重组人干扰素α2b"
    assert main.clean_drug_name("葡萄糖(5%)注射液") == "葡萄糖(5%)注射液"
    # 整串都是分隔符/标点时不给名字
    assert main.split_drug_names("，。；") == []


def test_manual_endpoint_rejects_bad_id(client):
    """说明书下载接口：非法编号 400，没收录 404。"""
    assert client.get("/manual/not-a-hex-id").status_code == 400
    assert client.get("/manual/deadbeefdeadbeefdeadbeef").status_code == 404


def test_subtype_validation_ignores_parentheticals():
    """原文带（CLL）/（SLL），大模型给的子类没有括号，不能被当成「原文里没有」拒掉。"""
    import indication_llm as L

    full = "①成人慢性淋巴细胞白血病（CLL）/小淋巴细胞淋巴瘤（SLL）患者。"
    assert L.subset_valid("慢性淋巴细胞白血病/小淋巴细胞淋巴瘤", "淋巴瘤", full)
    assert L._valid("慢性淋巴细胞白血病/小淋巴细胞淋巴瘤", full)


def test_regex_cleanup_strips_age_prefix():
    """没有走大模型归一的行走正则清洗：去掉人群词，简称取「最后的疾病名（大类）」，
    具体病名放到分型（中文里最末才是名词，前面都是定语）。"""
    from agent import _regex_short_cleanup

    products = [{"generic_name": "奥布替尼片", "indications": [
        {"indication_short": "成人慢性淋巴细胞白血病",
         "indication_full": "①成人慢性淋巴细胞白血病（CLL）/小淋巴细胞淋巴瘤（SLL）患者。"},
    ]}]
    _regex_short_cleanup(products)
    row = products[0]["indications"][0]
    # 大类（白血病）由 think 模型给；正则路径只负责去掉人群词
    assert row["indication_short"] == "慢性淋巴细胞白血病"


def test_nmpa_core_name_keeps_different_drugs_apart():
    """「注射用环磷酰胺」「环磷酰胺片」是同一个药，「注射用异环磷酰胺」不是。"""
    from nmpa_source import _core

    assert _core("注射用环磷酰胺") == "环磷酰胺"
    assert _core("环磷酰胺片") == "环磷酰胺"
    assert _core("注射用异环磷酰胺") == "异环磷酰胺"


def test_slash_joined_indications_are_split():
    """「慢性淋巴细胞白血病（CLL）/小淋巴细胞淋巴瘤（SLL）」要拆成两条；
    但 NK/T、中/长链 这种斜杠是名字一部分的不能拆。"""
    from indication_regex import _split_slash_names

    assert _split_slash_names(["慢性淋巴细胞白血病（CLL）/小淋巴细胞淋巴瘤（SLL）"]) == [
        "慢性淋巴细胞白血病（CLL）", "小淋巴细胞淋巴瘤（SLL）"]
    assert _split_slash_names(["结外NK/T细胞淋巴瘤"]) == ["结外NK/T细胞淋巴瘤"]
    assert _split_slash_names(["中/长链脂肪乳"]) == ["中/长链脂肪乳"]


def test_numbered_block_splits_slash_subtypes():
    """一条编号里并列两个病名时，最终要出两行，简称分别取大类。"""
    import re

    import agent
    from indication_regex import (
        _short, _split_by_disease_label, _split_long_labeled_part, _split_numbered,
        _split_product_sentences, _split_slash_names,
    )

    block = ("1）既往至少接受过一种治疗的套细胞淋巴瘤（MCL）成人患者。"
             "2）慢性淋巴细胞白血病（CLL）/小淋巴细胞淋巴瘤（SLL）成人患者。")
    pieces = [
        piece
        for part in _split_numbered(re.sub(r"\s+", "", block))
        for labeled in _split_by_disease_label(part)
        for sub in _split_product_sentences(labeled)
        for piece in _split_slash_names(_split_long_labeled_part(sub))
        if _short(piece)
    ]
    assert len(pieces) == 3
    products = [{"generic_name": "泽布替尼胶囊", "indications": [
        {"indication_short": _short(p), "indication_full": p} for p in pieces]}]
    agent._regex_short_cleanup(products)
    shorts = [i["indication_short"] for i in products[0]["indications"]]
    assert "慢性淋巴细胞白血病" in shorts and "小淋巴细胞淋巴瘤" in shorts


def test_web_product_fallback_skips_when_products_exist():
    """已有产品时不做网搜建档（避免多花钱、多出重复行）。"""
    from agent import _build_product_from_web

    products = [{"generic_name": "环磷酰胺", "indications": []}]
    _build_product_from_web("环磷酰胺", products)
    assert len(products) == 1


def test_web_date_accepts_year_only():
    """老药常常只有年份：2001年首次在中国获批 → 存「2001年」，不硬编月份。"""
    from agent import _validate_web_date

    assert _validate_web_date("2001") == "2001年"
    assert _validate_web_date("2001年首次在中国获得批准上市") == "2001年"
    assert _validate_web_date("1959-11") == "1959-11"
    assert _validate_web_date("2020年4月") == "2020-04"
    assert _validate_web_date("") == ""


def test_low_source_note_only_when_no_file_and_no_date():
    """没有医保局材料、又没有上市时间的行才写数据来源说明。"""
    from agent import _mark_low_source_products

    products = [
        {"generic_name": "环磷酰胺", "nhsa_pdf_url": "", "nhsa_ppt_url": "",
         "china_approval_date": "", "origin_type": "原研"},
        {"generic_name": "某仿制药", "nhsa_pdf_url": "", "nhsa_ppt_url": "",
         "china_approval_date": "", "origin_type": "仿制"},
        {"generic_name": "有文件", "nhsa_pdf_url": "http://x", "nhsa_ppt_url": "", "china_approval_date": ""},
        {"generic_name": "有时间", "nhsa_pdf_url": "", "nhsa_ppt_url": "", "china_approval_date": "1959-11"},
    ]
    _mark_low_source_products(products)
    assert products[0]["data_note"] == "该药品上市时间较早，仅返回进口原研药信息"
    assert products[1]["data_note"] == "该药品上市时间较早，仅有网搜信息，上市时间待核实"
    assert "data_note" not in products[2]
    assert "data_note" not in products[3]


def test_match_source_keeps_real_url_only():
    """大模型给的来源必须能对回搜索结果里的真实链接。"""
    from agent import _match_source

    hits = [{"url": "https://synapse.zhihuiya.com/drug/a1c7", "title": "Cyclophosphamide"},
            {"url": "https://www.hengrui.com/media/detail-78.html", "title": "恒瑞"}]
    assert _match_source("https://synapse.zhihuiya.com/drug/a1c7", hits) == "https://synapse.zhihuiya.com/drug/a1c7"
    # 只给域名 → 对回同域名的真实链接
    assert _match_source("https://synapse.zhihuiya.com/other", hits) == "https://synapse.zhihuiya.com/drug/a1c7"
    assert _match_source("", hits) == ""


def test_is_valid_drug_name_flags_special_chars():
    """前端/接口用的是「直接拒绝并提示」，不是偷偷清洗。"""
    assert main.is_valid_drug_name("利妥昔单抗")
    assert main.is_valid_drug_name("中/长链脂肪乳")
    assert main.is_valid_drug_name("重组人干扰素α2b")
    assert main.is_valid_drug_name("葡萄糖(5%)注射液")
    assert main.is_valid_drug_name("利妥昔单抗(美罗华)")
    assert not main.is_valid_drug_name("利妥昔单抗-")
    assert not main.is_valid_drug_name("利妥昔单抗。")
    assert not main.is_valid_drug_name("利 妥昔")      # 空格也算
    assert not main.is_valid_drug_name("A")


def test_catalog_paths_skips_excel_lock_file(tmp_path):
    from build_dict import catalog_paths

    (tmp_path / "2019年国家医保药品目录.xlsx").write_bytes(b"")
    (tmp_path / "~$2019年国家医保药品目录.xlsx").write_bytes(b"")
    (tmp_path / "~$2025年国家医保药品目录（含商业健康保险创新药品目录）.xlsx").write_bytes(b"")

    found = catalog_paths(str(tmp_path))
    assert [year for year, _ in found] == [2019]


def test_split_concat_names_splits_two_drugs_in_one_cell():
    from build_dict import split_concat_names

    vocab = {"水飞蓟宾", "水飞蓟宾葡甲胺"}
    assert split_concat_names("水飞蓟宾\n水飞蓟宾葡甲胺", vocab) == ["水飞蓟宾", "水飞蓟宾葡甲胺"]


def test_split_concat_names_keeps_wrapped_spec_list():
    """换行发生在括号里 → 只是一个名字折行，不能拆。"""
    from build_dict import split_concat_names

    text = "复方氨基酸（18AA、18AA-Ⅰ、\n18AA-Ⅱ、18AA-Ⅲ、18AA-Ⅴ）"
    assert split_concat_names(text, {"复方氨基酸(18AA)"}) == ["复方氨基酸（18AA、18AA-Ⅰ、18AA-Ⅱ、18AA-Ⅲ、18AA-Ⅴ）"]


def test_split_concat_names_collapses_roman_numeral_variants():
    """同一药的多规格：去掉前缀只剩 Ⅰ/Ⅱ → 收成主名，不拆成假药。"""
    from build_dict import split_concat_names

    text = "单硝酸异山梨酯\n单硝酸异山梨酯Ⅰ\n单硝酸异山梨酯Ⅱ"
    assert split_concat_names(text, {"单硝酸异山梨酯"}) == ["单硝酸异山梨酯"]


def test_split_concat_names_keeps_fixed_combination():
    """真复方（没有换行、两段都不是已知药名并列）保持原样。"""
    from build_dict import split_concat_names

    assert split_concat_names("阿莫西林舒巴坦", {"阿莫西林", "舒巴坦"}) == ["阿莫西林舒巴坦"]
    assert split_concat_names("布地奈德福莫特罗", {"布地奈德", "福莫特罗"}) == ["布地奈德福莫特罗"]


def test_form_alias_follows_fanjian():
    """凡例附表1：具体剂型归到合并归类剂型。"""
    from build_dict import load_form_alias

    alias = load_form_alias(DEFAULT_CATALOG_DIR)
    assert alias.get("片剂") == "口服常释剂型"
    assert alias.get("注射液") == "注射剂"
    assert alias.get("滴眼液") == "滴眼剂"
    assert alias.get("口服常释剂型") == "口服常释剂型"


def test_alias_matches_old_name():
    entry = main._match_nhi("多拉司琼", "注射剂")
    assert entry is not None
    assert entry["generic_name"] == "甲磺酸多拉司琼注射液"
    assert entry["aliases"]


def test_alias_key_matches_form_variant():
    entry = main._match_nhi("丁细牙痛胶囊", "胶囊")
    assert entry is not None
    assert entry["generic_name"] == "丁细牙痛胶囊"
    assert entry["dosage_form"] == "胶囊剂"


def test_parenthesis_forms_stay_in_dosage_form():
    """原来「一个条目覆盖多剂型」靠 split_to 注释，现在直接写进剂型字段。"""
    merged = main._match_nhi("脑血康片（滴丸）", "滴丸")
    assert merged is not None
    assert "滴丸" in merged["dosage_form"]
    assert "2021" in merged["restriction_timeline"]
    assert "2026" in merged["restriction_timeline"]


def test_flatten_returns_execution_date():
    data = {
        "generic_name": "甲磺酸多拉司琼注射液",
        "drug_type": "测试类型",
        "products": [{
            "generic_name": "甲磺酸多拉司琼注射液",
            "brand_name": "",
            "manufacturer": "",
            "origin_type": "原研",
            "dosage_form": "注射剂",
            "china_approval_date": "2020年",
            "indications": [{"indication_short": "放化疗且吞咽困难患者", "approval_date": "2020年"}],
        }],
    }
    rows = main.flatten_to_rows(data)
    assert rows
    # 药品级：不能早于该产品上市时间（2020 上市的药不可能 2017 年就进医保）
    assert rows[0]["drug_insurance_date"] == "2020年1月1日"
    # 适应症级：医保目录优先，不因获批时间去否定目录年份（只保留状态文字一个字段）
    assert rows[0]["insurance_status_text"].startswith("2017年进入")


def test_asthma_display_keeps_subtype():
    display, subtype = main._display_indication("重度嗜酸粒细胞性哮喘")
    assert display == "哮喘"
    assert subtype == "重度嗜酸粒细胞性哮喘"

    display, subtype = main._display_indication("过敏性哮喘")
    assert display == "哮喘"
    assert subtype == "过敏性哮喘"


def test_indication_alias_matching():
    mepo = main._match_nhi("美泊利珠单抗注射液", "注射剂")
    assert main._derive_insurance_year(mepo, "COPD维持治疗", "2025-12") == "2027年1月1日"
    assert main._derive_insurance_year(mepo, "SEA维持治疗", "") == "2025年1月1日"
    assert main._derive_insurance_year(mepo, "EGPA维持治疗", "") == "2025年1月1日"

    beli = main._match_nhi("注射用贝利尤单抗", "注射剂")
    assert main._derive_insurance_year(beli, "狼疮性肾炎", "2024-03") == "2024年1月1日"


def test_multi_subtype_uses_detail_in_short():
    data = {
        "generic_name": "测试哮喘药",
        "products": [{
            "generic_name": "测试哮喘药",
            "origin_type": "原研",
            "dosage_form": "注射剂",
            "indications": [
                {"indication_short": "过敏性哮喘", "indication_full": "过敏性哮喘"},
                {"indication_short": "重度嗜酸粒细胞性哮喘", "indication_full": "重度嗜酸粒细胞性哮喘"},
            ],
        }],
    }
    rows = main.flatten_to_rows(data)
    # 简称统一最简大类，细分放“适应症分型”
    assert {r["indication_short"] for r in rows} == {"哮喘"}
    assert {r["indication_subtype"] for r in rows} == {"过敏性哮喘", "重度嗜酸粒细胞性哮喘"}

    data["products"][0]["indications"] = [{"indication_short": "过敏性哮喘", "indication_full": "过敏性哮喘"}]
    rows = main.flatten_to_rows(data)
    assert rows[0]["indication_short"] == "哮喘"
    assert rows[0]["indication_subtype"] == "过敏性哮喘"


def test_row_level_specification_and_brand_precedence():
    data = {
        "generic_name": "测试规格药",
        "products": [{
            "generic_name": "测试规格药",
            "brand_name": "原商品名",
            "origin_type": "原研",
            "dosage_form": "装置",
            "specification": "10.8mg, 3.6mg",
            "indications": [
                {"indication_short": "前列腺癌", "specification": "10.8mg", "brand_name": "别家商品名"},
                {"indication_short": "乳腺癌", "specification": "3.6mg"},
            ],
        }],
    }
    rows = main.flatten_to_rows(data)
    assert [r["specification"] for r in rows] == ["10.8mg", "3.6mg"]
    assert all(r["brand_name"] == "原商品名" for r in rows)


def test_regex_dosage_fields():
    parsed = _regex_dosage_fields("本品采用静脉输注的方式给药，推荐剂量为200mg，每3周给药1次。")
    assert parsed["dosage_single"] == "200mg"
    assert parsed["frequency"] == "每3周给药1次"
    assert parsed["route"] == "静脉输注"


def test_insurance_status_entry_and_exit():
    nhi = {
        "restriction_timeline": {
            "2021": "经典型霍奇金淋巴瘤；尿路上皮癌",
            "2022": "经典型霍奇金淋巴瘤；尿路上皮癌；鳞状非小细胞肺癌一线",
            "2023": "经典型霍奇金淋巴瘤；尿路上皮癌；鳞状非小细胞肺癌一线",
            "2024": "经典型霍奇金淋巴瘤；尿路上皮癌；鳞状非小细胞肺癌一线",
            "2025": "经典型霍奇金淋巴瘤；尿路上皮癌；鳞状非小细胞肺癌一线",
            "2026": "尿路上皮癌；鳞状非小细胞肺癌一线",
        }
    }
    assert main._insurance_status_text(nhi, "经典型霍奇金淋巴瘤", "霍奇金淋巴瘤") == "2021年进入，2026年退出"
    assert main._insurance_status_text(nhi, "尿路上皮癌", "尿路上皮癌") == "2021年进入"


def test_numbered_indications_split_rules():
    combined = "【1】经典型霍奇金淋巴瘤 本品适用于... 【2】非鳞状非小细胞肺癌（1）本品联合...（2）本品联合..."
    rows = _split_numbered_indications([{
        "indication_short": "经典型霍奇金淋巴瘤",
        "indication_full": combined,
        "approval_date": "2026-05",
        "approval_country": "中国",
    }])
    assert [r["indication_short"] for r in rows] == ["经典型霍奇金淋巴瘤", "非鳞状非小细胞肺癌"]

    paren_only = "非鳞状非小细胞肺癌（1）本品联合...（2）本品联合..."
    rows = _split_numbered_indications([{"indication_short": "非鳞状非小细胞肺癌", "indication_full": paren_only}])
    assert len(rows) == 1

    line_numbered = """1、经典型霍奇金淋巴瘤 本品...
2、非鳞状非小细胞肺癌 本品..."""
    rows = _split_numbered_indications([{"indication_short": "x", "indication_full": line_numbered}])
    assert [r["indication_short"] for r in rows] == ["经典型霍奇金淋巴瘤", "非鳞状非小细胞肺癌"]


def test_strength_from_text():
    assert _strength_from_text("醋酸戈舍瑞林缓释植入剂10.8mg【适应症】前列腺癌") == "10.8mg"
    assert _strength_from_text("3.6mg 前列腺癌；乳腺癌；子宫内膜异位症") == "3.6mg"
    assert _strength_from_text("10.8mg 和 3.6mg 两种规格") == ""


def test_chinese_brand_filter_and_no_override():
    assert _is_chinese_brand("诺和盈")
    assert not _is_chinese_brand("Wegovy")
    assert _clean_brand_name("Wegovy") == "Wegovy"
    assert main._resolve_brand("诺和盈", "诺和泰") == "诺和盈"
    assert main._resolve_brand("茁乐", "蜀阳舒乐") == "茁乐"


def test_manufacturer_truncated_suffix():
    assert main.normalize_manufacturer("泰州迈博太科有限公") == "泰州迈博太科"
    assert main.normalize_manufacturer("泰州迈博太科有限公司") == "泰州迈博太科"
    assert main.normalize_manufacturer("上市许可持有人（授权企业）") == ""


def test_drug_to_dict_strips_control_characters():
    drug = Drug(generic_name="测试药", brand_name="品\x00牌")
    result = main._drug_to_dict(drug)
    assert result["brand_name"] == "品牌"


def test_short_name_cleanup_strips_trailing_colon():
    from agent import _regex_short_cleanup

    products = [{"indications": [
        {"indication_full": "【4】食管鳞状细胞癌：本品联合含氟尿嘧啶类和铂类药物用于一线治疗。", "indication_short": "x"},
        {"indication_full": "宫颈癌:本品单药用于既往治疗失败的患者", "indication_short": "宫颈癌:"},
    ]}]
    _regex_short_cleanup(products)
    assert [i["indication_short"] for i in products[0]["indications"]] == ["食管癌", "宫颈癌"]


def test_indication_regex_short_strips_colon():
    from indication_regex import _short

    assert _short("宫颈癌:本品单药用于既往接受含铂化疗治疗失败的复发或转移性宫颈癌患者的治疗") == "宫颈癌"
    assert _short("【2】小细胞肺癌：本品联合卡铂和依托泊苷用于一线治疗。") == "小细胞肺癌"


def test_display_indication_keeps_lung_subtypes():
    assert main._display_indication("非小细胞肺癌") == ("非小细胞肺癌", "")
    assert main._display_indication("小细胞肺癌") == ("小细胞肺癌", "")


def test_insurance_status_covers_non_hardcoded_diseases():
    cervical = {"restriction_timeline": {
        "2025": "既往接受含铂化疗治疗失败的复发或转移性宫颈癌患者的治疗。",
        "2026": "1.既往接受含铂化疗治疗失败的复发或转移性宫颈癌患者的治疗；2.联合紫杉醇和铂类用于持续、复发或转移性宫颈癌的一线治疗。",
    }}
    assert main._insurance_status_text(cervical, "宫颈癌:本品单药用于既往治疗失败", "宫颈癌") == "2025年进入"
    assert main._insurance_status_text(
        cervical, "本品联合紫杉醇和铂类用于持续、复发或转移性宫颈癌的一线治疗", "宫颈癌"
    ) == "2026年进入"

    atopic = {"restriction_timeline": {"2021": "限对传统治疗无效的中重度特应性皮炎患者"}}
    assert main._insurance_status_text(atopic, "特应性皮炎", "特应性皮炎") == "2021年进入"

    nmo = {"restriction_timeline": {"2023": "限抗水通道蛋白4抗体阳性的视神经脊髓炎谱系疾病成人患者"}}
    assert main._insurance_status_text(nmo, "视神经脊髓炎谱系疾病", "视神经脊髓炎") == "2023年进入"


def test_country_dedupe_merges_alias_and_drops_web_duplicate():
    rows = [
        {"generic_name": "度普利尤单抗注射液", "manufacturer": "赛诺菲", "indication_short": "鼻窦炎",
         "indication_full": "慢性鼻窦炎伴鼻息肉", "approval_country": "美国"},
        {"generic_name": "度普利尤单抗注射液", "manufacturer": "赛诺菲", "indication_short": "慢性鼻窦炎伴鼻息肉",
         "indication_full": "慢性鼻窦炎伴鼻息肉（CRSwNP）成人患者", "approval_country": "美国"},
    ]
    assert len(main._country_dedupe_rows(rows)) == 1

    official = {
        "generic_name": "伊奈利珠单抗注射液", "manufacturer": "常州恒邦",
        "indication_short": "视神经脊髓炎",
        "indication_full": "本品适用于抗水通道蛋白4（AQP4）抗体阳性的视神经脊髓炎谱系疾病（NMOSD）成人患者的治疗",
        "approval_country": "中国", "nhsa_pdf_url": "http://example.com/a.pdf",
    }
    phantom = {
        "generic_name": "伊奈利珠单抗", "manufacturer": "江苏豪森", "indication_short": "NMOSD",
        "indication_full": "适用于抗水通道蛋白4（AQP4）抗体阳性的视神经脊髓炎谱系疾病（NMOSD）成人患者的治疗",
        "approval_country": "中国", "nhsa_pdf_url": "",
    }
    assert len(main._country_dedupe_rows([official, phantom])) == 1


def test_web_full_text_duplicates_keep_latest_date():
    base = {
        "generic_name": "美泊利珠单抗注射液",
        "brand_name": "新可来",
        "manufacturer": "葛兰素史克",
        "origin_type": "原研",
        "approval_country": "中国",
        "indication_short": "嗜酸性粒细胞增多综合征",
        "indication_subtype": "高嗜酸性粒细胞增多综合征",
    }
    rows = [
        {**base,
         "indication_full": "用于成人和12岁及以上青少年无明确的非血液学继发性病因的高嗜酸性粒细胞增多综合征(HES)的治疗。",
         "indication_approval_date": "2026-06"},
        {**base,
         "indication_full": "成人和12岁及以上青少年无明确的非血液学继发性病因的高嗜酸性粒细胞增多综合征(HES)的治疗",
         "indication_approval_date": "2025-12"},
    ]
    result = main._drop_web_full_text_duplicates(rows)
    assert len(result) == 1
    assert result[0]["indication_approval_date"] == "2026-06"


def test_inherit_guidelines_filters_by_disease_and_line():
    from agent import _inherit_pdf_indication_fields

    rows = [
        {"indication_full": "1.经典型霍奇金淋巴瘤的治疗。"},
        {"indication_full": "3.鳞状非小细胞肺癌的一线治疗。"},
        {"indication_full": "6.非小细胞肺癌新辅助及辅助治疗。"},
        {"indication_full": "7.广泛期小细胞肺癌的一线治疗。"},
    ]
    original = [{
        "indication_short": "非小细胞肺癌",
        "guidelines": [
            {"name": "《CSCO非小细胞肺癌诊疗指南》", "recommendation": "推荐用于围术期治疗（新辅助+辅助治疗）"},
        ],
    }, {
        "indication_short": "小细胞肺癌",
        "guidelines": [
            {"name": "《CSCO小细胞肺癌诊疗指南》", "recommendation": "广泛期小细胞肺癌一线治疗"},
        ],
    }]
    _inherit_pdf_indication_fields(rows, original)

    assert "guidelines" not in rows[0]
    assert [g["name"] for g in rows[1]["guidelines"]] == ["《CSCO非小细胞肺癌诊疗指南》"]
    assert rows[1]["guidelines"][0]["recommendation"] == ""
    assert rows[2]["guidelines"][0]["recommendation"].startswith("推荐用于围术期")
    assert [g["name"] for g in rows[3]["guidelines"]] == ["《CSCO小细胞肺癌诊疗指南》"]


def test_pdf_cover_manufacturer_joins_wrapped_lines():
    import pymupdf
    from skill_vision_parser import _extract_pdf_key_info

    doc = pymupdf.open()
    page = doc.new_page()
    for i, line in enumerate(["企业名称 ：", "上海复宏瑞霖生物技术有", "限公司"]):
        page.insert_text((72, 72 + i * 18), line, fontname="china-s", fontsize=11)
    res = _extract_pdf_key_info(doc.tobytes())
    assert res["manufacturer"] == "上海复宏瑞霖生物技术有限公司"


def test_normalize_disease_keeps_lung_subtypes():
    from agent import _normalize_disease_with_dict

    assert _normalize_disease_with_dict("非小细胞肺癌") == "非小细胞肺癌"
    assert _normalize_disease_with_dict("非鳞状非小细胞肺癌") == "非小细胞肺癌"
    assert _normalize_disease_with_dict("小细胞肺癌") == "小细胞肺癌"
    assert _normalize_disease_with_dict("肺癌") == "肺癌"


def test_disease_mentioned_expands_common_abbreviations():
    from agent import _disease_mentioned

    assert _disease_mentioned("中重度慢阻肺患者", "慢性阻塞性肺疾病")
    assert not _disease_mentioned("特应性皮炎", "慢性阻塞性肺疾病")
    assert _disease_mentioned("CSCO NSCLC 指南", "非小细胞肺癌")
    assert not _disease_mentioned("非小细胞肺癌", "小细胞肺癌")


def test_pdf_indication_section_stops_before_insurance_range():
    import pymupdf
    from agent import _pdf_indication_section

    doc = pymupdf.open()
    page = doc.new_page()
    lines = [
        "说明书全部适应症/功能主治",
        "1、用于成人和12岁及以上青少年重度嗜酸粒细胞性哮喘(SEA)的维持治疗。"
        "2、用于成人嗜酸性肉芽肿性多血管炎（EGPA）。",
        "现行医保目录的医保支付范围",
        "限：1.成人和12岁及以上青少年重度嗜酸粒细胞性哮喘(SEA)的维持治疗；"
        "2.成人嗜酸性肉芽肿性多血管炎(EGPA)。",
    ]
    for i, line in enumerate(lines):
        page.insert_text((72, 72 + i * 18), line, fontname="china-s", fontsize=9)

    section = _pdf_indication_section(doc.tobytes())
    assert "重度嗜酸粒细胞性哮喘" in section
    assert "嗜酸性肉芽肿性多血管炎" in section
    assert "现行医保目录" not in section


def test_initial_indication_date_falls_back_to_latest_official_date():
    import pymupdf
    from agent import _initial_indication_date_from_pdf

    doc = pymupdf.open()
    page = doc.new_page()
    for i, line in enumerate([
        "说明书全部适应症/功能主治",
        "1、用于成人和12岁及以上青少年重度嗜酸粒细胞性哮喘(SEA)的维持治疗。"
        "2、用于成人嗜酸性肉芽肿性多血管炎（EGPA）。",
        "现行医保目录的医保支付范围",
    ]):
        page.insert_text((72, 72 + i * 18), line, fontname="china-s", fontsize=9)

    section, date = _initial_indication_date_from_pdf(doc.tobytes(), "2021-11")
    assert "EGPA" in section
    assert date == "2021-11"


def test_indication_date_match_expands_abbreviation_when_dicts_off(monkeypatch):
    import agent

    monkeypatch.setattr(agent, "INDICATION_DICTS", False)
    assert agent._disease_mentioned_for_date(
        "用于未充分控制的以血嗜酸性粒细胞升高为特征的慢性阻塞性肺疾病（COPD）成人患者",
        "慢阻肺",
    )
    assert not agent._disease_mentioned_for_date("用于成人重度哮喘的维持治疗", "慢阻肺")


def test_indication_date_match_uses_full_text_not_background_name():
    import agent

    copd = {
        "indication_short": "慢阻肺",
        "indication_full": (
            "用于未充分控制的以血嗜酸性粒细胞升高为特征的"
            "慢性阻塞性肺疾病(COPD)成人患者的维持治疗"
        ),
    }
    noise = (
        "按照指南与共识，本品仅用于三联吸入疗法后仍控制不佳（仍有急性加重）且"
        "血嗜酸性粒细胞（EOS）≥150个/μL的COPD，此类危重患者非常有限，"
        "剔除合并哮喘（已在报销范围内），单纯COPD患者占比67%。"
    )
    assert not agent._indication_text_matches_date(noise, copd)
    assert agent._indication_text_matches_date(
        "用于未充分控制的以血嗜酸性粒细胞升高为特征的慢性阻塞性肺疾病（COPD）"
        "成人患者的维持治疗是，已获得注册批件",
        copd,
    )
    egpa = {"indication_full": "4.用于成人嗜酸性肉芽肿性多血管炎(EGPA)。"}
    assert agent._indication_text_matches_date(
        "1、用于成人和12岁及以上青少年重度嗜酸粒细胞性哮喘(SEA)的维持治疗。"
        "2、用于成人嗜酸性肉芽肿性多血管炎（EGPA）。",
        egpa,
    )


def test_egpa_unrestricted_insurance_needs_initial_date():
    nhi = {
        "restriction_timeline": {
            "2023": "无限制",
            "2024": "无限制",
            "2025": "限：1.成人嗜酸性肉芽肿性多血管炎(EGPA)。",
        }
    }
    full = "4.用于成人嗜酸性肉芽肿性多血管炎(EGPA)。"
    assert main._insurance_result(nhi, full, "血管炎", "2021-11") == "2023年进入"
    assert main._insurance_result(nhi, full, "血管炎", "") == "2025年进入"


def test_collect_ppt_text_reads_tables():
    import io
    from pptx import Presentation
    from pptx.util import Inches
    from skill_vision_parser import _collect_ppt_text

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "卡度尼利单抗获多部宫颈癌指南推荐"
    table = slide.shapes.add_table(2, 2, Inches(1), Inches(2), Inches(6), Inches(1)).table
    table.cell(0, 0).text = "CSCO宫颈癌诊疗指南（2024）"
    table.cell(1, 0).text = "卡度尼利单抗联合化疗±贝伐（1类）"
    buf = io.BytesIO()
    prs.save(buf)

    text = _collect_ppt_text(buf.getvalue())
    assert "CSCO宫颈癌诊疗指南（2024）" in text
    assert "卡度尼利单抗联合化疗±贝伐（1类）" in text


def test_extract_ppt_info_reads_guidelines(monkeypatch):
    import io, json
    from types import SimpleNamespace
    from pptx import Presentation
    import skill_vision_parser as svp

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "卡度尼利单抗获指南推荐"
    buf = io.BytesIO()
    prs.save(buf)

    payload = {
        "indication_approval_times": [],
        "guidelines": [{
            "indication_short": "宫颈癌",
            "name": "CSCO宫颈癌诊疗指南（2024）",
            "recommendation": "卡度尼利单抗联合化疗±贝伐（1类）",
            "level": "1类",
        }],
    }
    fake = SimpleNamespace(text=json.dumps(payload, ensure_ascii=False))
    monkeypatch.setattr(svp.llm_client, "chat", lambda *a, **k: fake)

    res = svp._extract_ppt_info(buf.getvalue())
    assert res["guidelines"][0]["name"] == "CSCO宫颈癌诊疗指南（2024）"
    assert res["guidelines"][0]["indication_short"] == "宫颈癌"


def test_attach_ppt_guidelines_matches_by_disease():
    from agent import _attach_ppt_guidelines

    indications = [{
        "indication_short": "宫颈癌",
        "indication_full": "本品联合紫杉醇和铂类化疗药物用于持续、复发或转移性宫颈癌的一线治疗",
    }]
    ppt_guidelines = [
        {"indication_short": "宫颈癌", "name": "CSCO宫颈癌诊疗指南（2024）",
         "recommendation": "卡度尼利单抗联合化疗±贝伐（I级推荐）", "level": "1类"},
        {"indication_short": "胃癌", "name": "CSCO胃癌诊疗指南（2025）",
         "recommendation": "卡度尼利单抗联合XELOX（1A类）", "level": "1A类"},
    ]
    _attach_ppt_guidelines(ppt_guidelines, indications)
    assert [g["name"] for g in indications[0]["guidelines"]] == ["CSCO宫颈癌诊疗指南（2024）"]


def test_extract_ppt_guidelines_multiline_slide_only_stays_on_page():
    import skill_vision_parser as svp

    text = "\n".join([
        "权威指南推荐",
        "1.参考文献脚注 2025年指南",
        "儿童重度嗜酸粒细胞性哮喘（SEA）",
        "儿童支气管哮喘诊断与防治指南",
        "（2025）1",
        "2026全球哮喘防治倡议（GINA）指南2",
        "嗜酸性肉芽肿性多血管炎（EGPA）",
        "《嗜酸性肉芽肿性多血管炎诊治",
        "多学科专家共识（2025年版）》3",
        "2025年英国风湿病学会（BSR）：",
        "ANCA相关性血管炎的管理4*",
        "",
        "公共健康影响：其他页面不能当作指南",
    ])
    guides = svp._extract_ppt_guidelines_slide(text)
    assert [(g["indication_short"], g["name"]) for g in guides] == [
        ("儿童重度嗜酸粒细胞性哮喘（SEA）", "儿童支气管哮喘诊断与防治指南（2025）"),
        ("儿童重度嗜酸粒细胞性哮喘（SEA）", "2026全球哮喘防治倡议（GINA）指南"),
        ("嗜酸性肉芽肿性多血管炎（EGPA）", "嗜酸性肉芽肿性多血管炎诊治多学科专家共识（2025年版）"),
        ("嗜酸性肉芽肿性多血管炎（EGPA）", "2025年英国风湿病学会（BSR）：ANCA相关性血管炎的管理"),
    ]


def test_attach_ppt_guidelines_does_not_cross_egpa_to_hes():
    from agent import _attach_ppt_guidelines

    indications = [
        {"indication_short": "高嗜酸性粒细胞增多综合征", "indication_full": "用于高嗜酸性粒细胞增多综合征(HES)的治疗。"},
        {"indication_short": "血管炎", "indication_full": "用于成人嗜酸性肉芽肿性多血管炎(EGPA)的治疗。"},
        {"indication_short": "哮喘", "indication_full": "用于儿童(6至<12岁)重度嗜酸粒细胞性哮喘(SEA)的维持治疗。"},
    ]
    ppt_guidelines = [
        {"indication_short": "儿童重度嗜酸粒细胞性哮喘（SEA）", "name": "儿童支气管哮喘诊断与防治指南（2025）", "recommendation": ""},
        {"indication_short": "嗜酸性肉芽肿性多血管炎（EGPA）", "name": "嗜酸性肉芽肿性多血管炎诊治多学科专家共识（2025年版）", "recommendation": ""},
    ]
    _attach_ppt_guidelines(ppt_guidelines, indications)
    assert indications[0].get("guidelines") is None
    assert [g["name"] for g in indications[1]["guidelines"]] == ["嗜酸性肉芽肿性多血管炎诊治多学科专家共识（2025年版）"]
    assert [g["name"] for g in indications[2]["guidelines"]] == ["儿童支气管哮喘诊断与防治指南（2025）"]


def test_filter_recommendation_keeps_matching_treatment_line():
    from agent import _filter_recommendation

    rec = ("持续、复发或转移性子宫颈癌的一线治疗：卡度尼利单抗联合化疗±贝伐（1类）；"
           "复发、转移性子宫颈癌的二线治疗：卡度尼利单抗（2A类）")
    first_line = "本品联合紫杉醇和铂类化疗药物用于持续、复发或转移性宫颈癌的一线治疗"
    second_line = "本品单药用于既往接受含铂化疗治疗失败的复发或转移性宫颈癌患者的治疗"
    assert "一线治疗" in _filter_recommendation(rec, first_line)
    assert "二线治疗" not in _filter_recommendation(rec, first_line)
    assert "二线治疗" in _filter_recommendation(rec, second_line)
    assert "卡度尼利单抗联合化疗±贝伐" not in _filter_recommendation(rec, second_line)


def test_judge_origin_region():
    from agent import _judge_origin_region

    assert _judge_origin_region("中国", "", "江苏恒瑞医药") == "国产"
    assert _judge_origin_region("美国", "", "赛诺菲") == "进口"
    assert _judge_origin_region("", "国药准字S20233106", "") == "国产"
    assert _judge_origin_region("", "", "赛诺菲") == "进口"
    assert _judge_origin_region("", "", "江苏恒瑞医药") == "国产"


def test_enrich_market_price(monkeypatch):
    import agent

    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: [
        {"title": "阿得贝利单抗", "url": "https://www.315jiage.cn/n483007", "content": "最低销售价格：￥9477.00"}
    ])
    monkeypatch.setattr(agent, "_call_llm", lambda prompt, cls, **kwargs: cls(
        price_market="￥9477.00/盒（600mg）", price_date="2026-11",
        source="https://www.315jiage.cn/n483007",
    ))
    products = [{"generic_name": "阿得贝利单抗注射液", "brand_name": "艾瑞利", "price_market": ""}]
    agent._enrich_market_price(products)
    assert products[0]["price_market"].startswith("￥9477.00")
    assert "兔灵" in products[0]["price_market"]


def test_flatten_carries_origin_region_and_prices(monkeypatch):
    monkeypatch.setattr(main, "_match_nhi", lambda *a, **k: {
        "price_medical_insurance": "52.60元(10mg/瓶)",
        "catalog_type": "基本医保",
        "insurance_category": "乙",
        "restriction_timeline": {},
    })
    data = {
        "generic_name": "测试药",
        "products": [{
            "generic_name": "测试药", "brand_name": "品牌", "manufacturer": "厂家",
            "origin_type": "原研", "origin_region": "国产",
            "price_market": "￥100.00/盒（兔灵 2026-11）",
            "indications": [{"indication_short": "适应症A", "indication_full": "适应症A", "approval_country": "中国"}],
        }],
    }
    rows = main.flatten_to_rows(data)
    assert rows[0]["origin_region"] == "国产"
    assert rows[0]["price_insurance"].startswith("52.60")
    assert "兔灵" in rows[0]["price_market"]


def test_approval_persists_in_db(client):
    from db import SessionLocal
    from models import Drug

    payload = {
        "generic_name": "PYTEST_APPROVE_DRUG",
        "brand_name": "测试品牌",
        "manufacturer": "测试厂家",
        "indication_short": "测试适应症",
        "indication_full": "测试适应症",
        "status": "DRAFT",
    }
    try:
        res = client.post("/drugs", json=payload)
        assert res.status_code == 200
        assert res.json()["status"] == "APPROVED"
        approved = client.get("/drugs").json()
        assert any(r["generic_name"] == "PYTEST_APPROVE_DRUG" for r in approved)
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name == "PYTEST_APPROVE_DRUG").delete()
            s.commit()


def test_clamp_indication_approval_date():
    # 方案 A：早于首次上市说明抽错了，留空待核实，不再用上市时间兜底
    assert main._clamp_indication_approval_date("2021-11", "2022-06", "中国") == ""
    assert main._clamp_indication_approval_date("2023-01", "2022-06", "中国") == "2023-01"
    assert main._clamp_indication_approval_date("2014-12", "2018-06", "美国") == "2014-12"
    assert main._clamp_indication_approval_date("", "2022-06", "中国") == ""


def test_insurance_status_distinguishes_squamous_and_her2():
    nhi = {"restriction_timeline": {
        "2021": "联合培美曲塞和卡铂用于非鳞状非小细胞肺癌的一线治疗",
        "2023": "局部晚期或转移性鳞状非小细胞肺癌的一线治疗",
    }}
    # 鳞状一线不应被 2021 的非鳞条款吸走
    assert main._insurance_status_text(
        nhi, "本品联合紫杉醇和卡铂用于局部晚期或转移性鳞状非小细胞肺癌患者的一线治疗", "非小细胞肺癌"
    ) == "2023年进入"

    uro = {"restriction_timeline": {
        "2022": "含铂化疗失败包括新辅助或辅助化疗12个月内进展的局部晚期或转移性尿路上皮癌的治疗",
        "2027": "联合维迪西妥单抗，用于治疗HER2表达的局部晚期或转移性尿路上皮癌",
    }}
    assert main._insurance_status_text(
        uro, "联合维迪西妥单抗，用于治疗HER2表达的局部晚期或转移性尿路上皮癌", "尿路上皮癌"
    ) == "2027年进入"
    # 老的尿路上皮癌仍然从 2022 开始
    assert main._insurance_status_text(
        uro, "含铂化疗失败包括新辅助或辅助化疗12个月内进展的局部晚期或转移性尿路上皮癌的治疗", "尿路上皮癌"
    ) == "2022年进入"


def test_validate_date_normalizes_and_drops_future():
    from agent import _validate_date

    assert _validate_date("2026年11月18日") == "2026-11-18"
    assert _validate_date("2024-10") == "2024-10"
    assert _validate_date("2024/3/5") == "2024-03-05"
    assert _validate_date("2027-06") == ""
    assert _validate_date("2024-13") == ""
    assert _validate_date("") == ""


def test_declaration_conditions_do_not_eat_page_break_continuation():
    """申报条件被 PDF 插在适应症中间时，不能把下一页的续行一起删掉。"""
    from indication_regex import _split_numbered

    block = (
        "1.适应症一。2.适应症二。"
        "3.本品联合紫杉醇和铂类药物或含"
        "1.2025年12月31日协议到期，且不申请调整医保支付范围的谈判药品。"
        "2.2025年12月31日协议到期，适应症或功能主治未发生重大变化，因适应症与医保支付范围不一致，主动申请调整支付范围的谈判药品。"
        "3.2020年1月1日至2025年6月30日期间，经国家药监部门批准，适应症或功能主治发生重大变化，主动申请调整医保支付范围的谈判药品和目录内其他药品。"
        "氟尿嘧啶类和铂类药物用于不可切除的局部晚期、复发或转移性食管鳞状细胞癌的一线治疗。"
        "4.本品适用于既往接受过一线标准化疗后进展或不可耐受的局部晚期或转移性食管鳞状细胞癌的治疗。"
    )
    parts = _split_numbered(block)
    assert len(parts) == 4
    assert parts[2].startswith("3.本品联合紫杉醇和铂类药物或含氟尿嘧啶类")
    assert parts[3].startswith("4.")


def test_approval_date_requires_evidence_sentence():
    from approval_dates import resolve_from_hits

    hits = [
        {"title": "鳞状 NSCLC 一线获批", "content": "2021年1月13日，NMPA 批准替雷利珠单抗联合化疗用于一线治疗晚期鳞状非小细胞肺癌。", "url": "https://a.com/x"},
        {"title": "鳞状 NSCLC 获批", "content": "2021年1月13日，替雷利珠单抗一线鳞状非小细胞肺癌获批。", "url": "https://b.com/y"},
        {"title": "上市", "content": "替雷利珠单抗于2019年12月获批上市，用于经典型霍奇金淋巴瘤。", "url": "https://c.com/z"},
    ]
    got = resolve_from_hits(
        hits, "非小细胞肺癌",
        "本品联合紫杉醇和卡铂用于局部晚期或转移性鳞状非小细胞肺癌患者的一线治疗", "2019-12",
    )
    assert got and got["date"] == "2021-01-13"


def test_approval_date_rejects_single_source_and_mismatched_qualifier():
    from approval_dates import resolve_from_hits

    one = [{"title": "获批", "content": "2021年6月，本品一线治疗非小细胞肺癌获批。", "url": "https://a.com"}]
    assert resolve_from_hits(one, "非小细胞肺癌", "一线治疗非小细胞肺癌", "") is None

    # 限定词不一致：原文是 HER2 尿路上皮，证据句没有 HER2
    mismatch = [
        {"title": "尿路上皮癌", "content": "2022年3月，本品含铂化疗失败后尿路上皮癌获批。", "url": "https://a.com"},
        {"title": "尿路上皮癌", "content": "2022年3月，含铂化疗失败的尿路上皮癌获批。", "url": "https://b.com"},
    ]
    assert resolve_from_hits(mismatch, "尿路上皮癌", "联合维迪西妥单抗治疗 HER2 表达的尿路上皮癌", "") is None

    # 与首次上市同月的“首次上市”句不能当适应症日期
    launch = [
        {"title": "上市", "content": "2024年5月，本品首次上市，用于非鳞状非小细胞肺癌的一线治疗。", "url": "https://a.com"},
        {"title": "上市", "content": "2024年5月，本品首次获批上市，用于非鳞状非小细胞肺癌。", "url": "https://b.com"},
    ]
    assert resolve_from_hits(launch, "非小细胞肺癌", "一线治疗非鳞状非小细胞肺癌", "2024-05") is None


def test_split_numbered_indications_drops_shared_approval_date():
    rows = _split_numbered_indications([{
        "indication_short": "非小细胞肺癌",
        "indication_full": "【1】非鳞状非小细胞肺癌：本品联合培美曲塞。【2】鳞状非小细胞肺癌：本品联合紫杉醇。",
        "approval_date": "2024-10-16",
        "approval_country": "中国",
    }])
    assert len(rows) == 2
    assert all(r["approval_date"] == "" for r in rows)


def test_short_cleanup_repairs_fragment_without_dictionary():
    from agent import _regex_short_cleanup

    products = [{"indications": [
        {
            "indication_full": "2.作为鼻内皮质类固醇的附加维持治疗药物，用于治疗全身性皮质类固醇和/或手术治疗无法充分控制疾病的慢性鼻窦炎伴鼻息肉（CRSwNP）成人患者；",
            "indication_short": "或手术治疗无法充分控制疾病",
        },
        {
            "indication_full": "与伊匹木单抗联合用于：不可切除或晚期肝细胞癌（HCC）成人患者的一线治疗",
            "indication_short": "与伊匹木单抗",
        },
        {
            "indication_full": "本品适用于不可切除或转移性黑色素瘤的一线治疗；",
            "indication_short": "黑色素瘤",
        },
    ]}]
    _regex_short_cleanup(products)
    # 正则路径给具体病名；大类（肝癌）由 think 模型给
    assert [i["indication_short"] for i in products[0]["indications"]] == [
        "慢性鼻窦炎伴鼻息肉", "肝细胞癌", "黑色素瘤",
    ]


def test_split_circled_sub_indications():
    from indication_regex import _split_numbered, _short

    block = ("【3】非小细胞肺癌：①非鳞状非小细胞肺癌：本品联合培美曲塞和卡铂用于一线治疗。"
             "②鳞状非小细胞肺癌：本品联合卡铂和白蛋白紫杉醇用于一线治疗。")
    parts = _split_numbered(block)
    assert len(parts) == 2
    assert [_short(p) for p in parts] == ["非小细胞肺癌", "非小细胞肺癌"]
    assert "①" in parts[0] and "②" in parts[1]
    assert "本品联合培美曲塞" in parts[0] and "本品联合卡铂" in parts[1]


def test_disease_covered_by_full_text():
    from agent import _disease_covered

    rows = [{
        "indication_full": "与伊匹木单抗联合用于不可切除或晚期肝细胞癌（HCC）成人患者的一线治疗、"
                           "不可切除或转移性结直肠癌患者的一线治疗、不可手术切除的恶性胸膜间皮瘤成人患者",
    }]
    assert _disease_covered("肝癌", rows)
    assert _disease_covered("结直肠癌", rows)
    assert _disease_covered("恶性胸膜间皮瘤", rows)
    assert not _disease_covered("胃癌", rows)


def test_flatten_overseas_insurance_not_applicable(monkeypatch):
    monkeypatch.setattr(main, "_match_nhi", lambda *a, **k: {
        "price_medical_insurance": "*", "catalog_type": "基本医保",
        "insurance_category": "乙", "restriction_timeline": {},
    })
    data = {
        "generic_name": "测试药",
        "products": [{
            "generic_name": "测试药", "brand_name": "品牌", "manufacturer": "厂家",
            "indications": [{
                "indication_short": "胃癌", "indication_full": "胃癌",
                "approval_country": "美国", "approval_date": "2020-01",
            }],
        }],
    }
    rows = main.flatten_to_rows(data)
    assert rows[0]["insurance_status_text"] == "不适用"


def test_normalize_compat_ideographs():
    from indication_regex import _normalize_compat

    assert _normalize_compat("说明书⽤法⽤量") == "说明书用法用量"
    assert _normalize_compat("纳⼊《国家基本药物⽬录》") == "纳入《国家基本药物目录》"


def test_split_unnumbered_keeps_subpopulation_sentences():
    from indication_regex import _split_numbered

    envafolimab = ("适用于不可切除或转移性微卫星高度不稳定（MSI-H）或错配修复基因缺陷型（dMMR）的成人晚期实体瘤患者。"
                   "包括既往经过氟尿嘧啶类、奥沙利铂和伊立替康治疗后出现疾病进展的晚期结直肠癌患者；"
                   "既往治疗后出现疾病进展且无满意替代治疗方案的其他晚期实体瘤患者。")
    assert len(_split_numbered(envafolimab)) == 1

    inebilizumab = ("本品适用于抗水通道蛋白4（AQP4）抗体阳性的视神经脊髓炎谱系疾病（NMOSD）成人患者的治疗。"
                    "本品适用于免疫球蛋白G4相关性疾病（IgG4-RD）成人患者。"
                    "本品与常规治疗药物联合用于治疗成人全身型重症肌无力（gMG）患者。")
    assert len(_split_numbered(inebilizumab)) == 3


def test_ppt_brand_strips_generic_label(monkeypatch):
    import io, json
    from types import SimpleNamespace
    from pptx import Presentation
    from pptx.util import Inches
    import skill_vision_parser as svp

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1))
    box.text = "商品名：恩维达®\n通用名：恩沃利单抗注射液"
    buf = io.BytesIO(); prs.save(buf)

    fake = SimpleNamespace(text=json.dumps({"indication_approval_times": [], "guidelines": []}, ensure_ascii=False))
    monkeypatch.setattr(svp.llm_client, "chat", lambda *a, **k: fake)
    res = svp._extract_ppt_info(buf.getvalue())
    assert res["brand_name"] == "恩维达"


def test_numbering_style_priority():
    from indication_regex import _split_numbered, _short

    right_paren = ("1）本品单药用于既往接受过二线及以上化疗失败的复发或转移性鼻咽癌患者的治疗。"
                   "2）本品联合顺铂和吉西他滨用于复发或转移性鼻咽癌患者的一线治疗。")
    parts = _split_numbered(right_paren)
    assert len(parts) == 2
    assert [_short(p) for p in parts] == ["鼻咽癌", "鼻咽癌"]

    labels = ("头颈部鳞状细胞癌：本品与含铂化疗联合用于复发性头颈部鳞状细胞癌的一线治疗。"
              "肝细胞癌：本品联合贝伐珠单抗用于不可切除或转移性肝细胞癌的治疗。")
    parts = _split_numbered(labels)
    assert [_short(p) for p in parts] == ["头颈部鳞状细胞癌", "肝细胞癌"]

    # 有【1】就不用里面的 1)
    nested = "【1】胃癌：本品联合化疗。1）一线治疗。2）二线治疗。【2】食管癌：本品单药。"
    parts = _split_numbered(nested)
    assert len(parts) == 2
    assert parts[0].startswith("【1】") and parts[1].startswith("【2】")


def test_drop_web_rows_covered_by_official():
    rows = [
        {"generic_name": "赛帕利单抗注射液", "indication_short": "经典型霍奇金淋巴瘤",
         "indication_full": "经典型霍奇金淋巴瘤本品适用于至少经过二线系统化疗的复发或难治性经典型霍奇金淋巴瘤",
         "nhsa_pdf_url": "http://x/a.pdf"},
        {"generic_name": "赛帕利单抗", "indication_short": "经典型霍奇金淋巴瘤",
         "indication_full": "复发或难治性经典型霍奇金淋巴瘤", "nhsa_pdf_url": ""},
        {"generic_name": "赛帕利单抗", "indication_short": "宫颈癌",
         "indication_full": "PD-L1表达阳性的宫颈癌", "nhsa_pdf_url": ""},
    ]
    result = main._drop_web_covered_rows(rows)
    assert len(result) == 2
    assert [r["indication_short"] for r in result] == ["经典型霍奇金淋巴瘤", "宫颈癌"]
    assert result[1]["generic_name"] == "赛帕利单抗"


def test_heading_style_and_bracket_labels():
    from indication_regex import _split_numbered, _short

    headings = "【特应性皮炎】本品用于治疗特应性皮炎。【结节性痒疹】本品用于治疗结节性痒疹。【哮喘】本品用于哮喘维持治疗。"
    assert [_short(p) for p in _split_numbered(headings)] == ["特应性皮炎", "结节性痒疹", "哮喘"]

    square = "[头颈部鳞状细胞癌]本品联合化疗用于一线治疗。[肝细胞癌]本品联合贝伐珠单抗用于肝细胞癌治疗。"
    assert [_short(p) for p in _split_numbered(square)] == ["头颈部鳞状细胞癌", "肝细胞癌"]

    # 没有冒号：病名直接接“本品”
    no_colon = ("经典型霍奇金淋巴瘤本品适用于至少经过二线系统化疗的复发或难治性经典型霍奇金淋巴瘤。"
                "宫颈癌本品适用于既往接受含铂化疗治疗失败的复发或转移性宫颈癌。")
    assert [_short(p) for p in _split_numbered(no_colon)] == ["霍奇金淋巴瘤", "宫颈癌"]


def test_numbered_sub_items_are_not_indications():
    from indication_regex import _split_numbered, _short

    asthma = ("【哮喘】本品适用于6岁及以上儿童和成人哮喘患者的维持治疗，其中包括："
              "1）经中-高剂量吸入性糖皮质激素（ICS）联合其他哮喘控制药物治疗后仍控制不佳的哮喘患者；"
              "2）口服糖皮质激素依赖性的哮喘患者。")
    parts = _split_numbered(asthma)
    assert len(parts) == 1
    assert _short(parts[0]) == "哮喘"


def test_web_inds_only_recent_and_uncovered():
    from agent import _drop_covered_web_inds, _keep_recent_web_inds, _recent_cutoff

    existing = [{"indication_short": "霍奇金淋巴瘤", "indication_full": "经典型霍奇金淋巴瘤，至少二线化疗后"}]
    inds = [
        {"indication_short": "霍奇金淋巴瘤", "indication_full": "复发或难治性霍奇金淋巴瘤", "approval_date": "2026-01"},
        {"indication_short": "宫颈癌", "indication_full": "PD-L1阳性宫颈癌", "approval_date": "2026-01"},
        {"indication_short": "鼻咽癌", "indication_full": "鼻咽癌一线", "approval_date": "2026-01"},
    ]
    kept = _drop_covered_web_inds(inds, existing)
    assert [i["indication_short"] for i in kept] == ["宫颈癌", "鼻咽癌"]

    cutoff = "2025-11"
    recent = _keep_recent_web_inds(
        [{"approval_date": "2026-01"}, {"approval_date": "2024-06"}, {"approval_date": ""}], cutoff
    )
    assert len(recent) == 1
    assert len(_recent_cutoff()) == 7


def test_add_latest_generics(monkeypatch):
    import agent

    # NMPA 境内批件没给出商品名 → 退回网搜
    monkeypatch.setattr(agent.nmpa_source, "list_domestic",
                        lambda *a, **k: {"total": 0, "rows": []})
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: [{"title": "x", "content": "新获批 安健宁"}])
    monkeypatch.setattr(agent, "_call_llm", lambda prompt, cls, **kwargs: cls(generics=[{
        "brand_name": "安健宁", "manufacturer": "海正博锐", "approval_date": "2026-01",
    }]))
    monkeypatch.setattr(agent, "_brand_matches_generic", lambda *a, **k: True)

    products = [{
        "generic_name": "阿达木单抗注射液", "brand_name": "修美乐", "manufacturer": "艾伯维",
        "origin_type": "原研", "origin_region": "进口", "dosage_form": "注射剂",
        "indications": [{"indication_short": "类风湿关节炎", "indication_full": "类风湿关节炎",
                         "approval_country": "中国", "approval_date": ""}],
    }]
    agent._add_latest_generics(products, "阿达木单抗注射液", "2025-11", {"修美乐"})
    assert len(products) == 2
    generic = products[1]
    assert generic["origin_type"] == "仿制"
    assert generic["brand_name"] == "安健宁"
    assert generic["indications"][0]["indication_short"] == "类风湿关节炎"


def test_nmpa_generics_built_from_official_list(monkeypatch):
    """境内批件里带商品名的企业直接建仿制行：厂家/文号/年份用官方数据，不再网搜。"""
    import agent

    monkeypatch.setattr(agent.nmpa_source, "list_domestic", lambda name, max_details=5: {
        "total": 2,
        "rows": [
            {"manufacturer": "海正博锐", "brand_name": "安健宁", "reg_no": "国药准字S20240029",
             "year": 2024, "dosage_form": "注射剂", "specification": "40mg/0.8ml",
             "reg_category": "治疗用生物制品：3.3类", "scope": "境内生产药品"},
            # 已经有的那家（原研艾伯维）不能再建一行
            {"manufacturer": "艾伯维", "brand_name": "修美乐", "reg_no": "S20200001",
             "year": 2020, "reg_category": "", "scope": "境内生产药品"},
        ],
    })

    def _no_web_search(*args, **kwargs):
        raise AssertionError("NMPA 已给出商品名时不该再网搜")

    monkeypatch.setattr(agent, "ds_search", _no_web_search)

    products = [{
        "generic_name": "阿达木单抗注射液", "brand_name": "修美乐", "manufacturer": "艾伯维",
        "origin_type": "原研", "origin_region": "进口", "dosage_form": "注射剂",
        "indications": [{"indication_short": "类风湿关节炎", "indication_full": "类风湿关节炎",
                         "approval_country": "中国", "approval_date": ""}],
    }]
    info = agent._add_latest_generics(products, "阿达木单抗注射液", "2025-11", {"修美乐"})
    assert len(products) == 2
    assert info["total"] == 2 and info["added"] == 1
    generic = products[1]
    assert generic["brand_name"] == "安健宁"
    assert generic["manufacturer"] == "海正博锐"
    assert generic["origin_type"] == "仿制"
    # 官方只到年份，别硬编月份
    assert generic["china_approval_date"] == "2024年"
    assert generic["specification"] == "40mg/0.8ml"


def test_nmpa_generics_build_rows_without_brand(monkeypatch):
    """境内批件没有商品名也要建档（厂家/年份先落地），商品名留给后面 CDE/网搜补。"""
    import agent

    monkeypatch.setattr(agent.nmpa_source, "list_domestic", lambda name, max_details=5: {
        "total": 1,
        "rows": [{"manufacturer": "药源生物科技（启东）有限公司", "brand_name": "",
                  "reg_no": "国药准字H20244222", "year": 2024, "dosage_form": "片剂",
                  "specification": "40mg", "scope": "境内生产药品"}],
    })
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("境内能建档就不该退回网搜")))

    products = [{
        "generic_name": "马来酸奈拉替尼片", "brand_name": "贺俪安", "manufacturer": "Excella",
        "origin_type": "原研", "origin_region": "进口", "dosage_form": "片剂",
        "indications": [{"indication_short": "乳腺癌", "indication_full": "乳腺癌",
                         "approval_country": "中国", "approval_date": ""}],
    }]
    agent._add_latest_generics(products, "马来酸奈拉替尼片", "2025-11", {"贺俪安"})
    assert len(products) == 2
    row = products[1]
    assert row["manufacturer"] == "药源生物科技"
    assert row["brand_name"] == ""
    assert row["china_approval_date"] == "2024年"
    assert row["indications"][0]["indication_short"] == "乳腺癌"
    # 适应症是照抄别人的，要标注清楚
    assert row["data_note"] == "参考原研"


def test_nmpa_generics_skip_modified_new_drug(monkeypatch):
    import agent

    monkeypatch.setattr(agent.nmpa_source, "list_domestic", lambda name, max_details=5: {
        "total": 1,
        "rows": [{
            "manufacturer": "湖南华纳大药厂股份有限公司", "brand_name": "",
            "reg_no": "国药准字H20210039", "year": 2021, "dosage_form": "颗粒剂",
            "specification": "0.5mg", "reg_category": "化药2.2类",
            "scope": "境内生产药品",
        }],
    })
    products = [{
        "generic_name": "恩替卡韦片", "brand_name": "博路定", "manufacturer": "百时美施贵宝",
        "origin_type": "原研", "dosage_form": "片剂",
        "indications": [{"indication_short": "乙型肝炎", "indication_full": "乙型肝炎",
                         "approval_country": "中国", "approval_date": ""}],
    }]
    info = agent._add_generics_from_nmpa(products, "恩替卡韦片", set())
    assert len(products) == 1
    assert info["added"] == 0


def test_nmpa_generics_built_without_origin_indications(monkeypatch):
    """原研暂无适应症时也照常建仿制行；超过 5 家只取最早的 3 家。"""
    import agent

    rows = [
        {"manufacturer": f"仿制厂家{i}", "brand_name": "", "year": 2018 + i,
         "reg_no": f"国药准字H{2018 + i}0001", "dosage_form": "片剂",
         "specification": "10mg", "reg_category": "", "scope": "境内生产药品"}
        for i in range(6)
    ]
    calls = []

    def fake_list(name, max_details=5):
        calls.append((name, max_details))
        return {"total": 8, "rows": rows[:max_details], "search_total": 36}

    monkeypatch.setattr(agent.nmpa_source, "list_domestic", fake_list)
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("境内已能建档，不应退回网搜")))
    products = [{
        "generic_name": "某药片", "brand_name": "原研名", "manufacturer": "外企",
        "origin_type": "原研", "dosage_form": "片剂", "indications": [],
    }]
    info = agent._add_latest_generics(products, "某药片", "2025-11", set())
    assert calls == [("某药片", 7)]
    assert info["total"] == 8 and info["added"] == 3 and info["truncated"] is True
    generics = products[1:]
    assert [p["manufacturer"] for p in generics] == ["仿制厂家0", "仿制厂家1", "仿制厂家2"]
    assert all(p["indications"] == [] and p["data_note"] == "" for p in generics)


def test_nmpa_generics_truncated_after_three(monkeypatch):
    """仿制药超过 3 家只建 3 行，并把 total/truncated 带出去给前端提示。"""
    import agent

    rows = [{"manufacturer": f"厂家{i}", "brand_name": "", "year": 2020 + i, "reg_no": f"H{2020 + i}"}
            for i in range(5)]
    monkeypatch.setattr(agent.nmpa_source, "list_domestic", lambda name, max_details=5: {
        "total": 12, "rows": rows[:max_details]})
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: [])

    products = [{
        "generic_name": "某药片", "brand_name": "原研名", "manufacturer": "外企",
        "origin_type": "原研", "dosage_form": "片剂",
        "indications": [{"indication_short": "乳腺癌", "indication_full": "乳腺癌",
                         "approval_country": "中国", "approval_date": ""}],
    }]
    info = agent._add_latest_generics(products, "某药片", "2025-11", set())
    assert len(products) == 4            # 原研 1 + 仿制 3
    assert info["added"] == 3
    assert info["total"] == 12
    assert info["truncated"] is True


def test_nmpa_domestic_rows_grouped_by_manufacturer():
    """一个企业多个批准文号只留最早的；生产单位为空的也保留（空厂家也建档）。"""
    from nmpa_source import _group_by_manufacturer

    rows = [
        {"manufacturer": "齐鲁制药有限公司", "reg_no": "国药准字S20258024"},
        {"manufacturer": "齐鲁制药有限公司", "reg_no": "国药准字S20240029"},
        {"manufacturer": "上海复宏汉霖生物医药有限公司", "reg_no": "国药准字S20200019"},
        {"manufacturer": "", "reg_no": "国药准字S20260001"},
    ]
    grouped = _group_by_manufacturer(rows)
    assert len(grouped) == 3
    qilu = next(r for r in grouped if r["manufacturer"] == "齐鲁制药有限公司")
    assert qilu["reg_no"] == "国药准字S20240029"
    assert any(r["manufacturer"] == "" for r in grouped)


def test_conditional_approval_sentence_is_not_an_indication():
    """「本适应症是基于替代终点…附条件批准」是审批说明，不能变成一条适应症。

    吡咯替尼说明书原文里，这句和「完全批准将取决于…」紧跟在新辅助治疗后面，
    以前按句号拆开后会多出两条假适应症，简称还是「本适应症是基于替代终点病」。
    """
    import re

    from indication_regex import (
        _is_indication_piece, _short, _split_by_disease_label, _split_long_labeled_part,
        _split_numbered, _split_product_sentences, _split_slash_names,
    )

    assert _is_indication_piece("本适应症是基于替代终点病理完全缓解率的提高给予的附条件批准") is False
    assert _is_indication_piece("本适应症的完全批准将取决于正在开展的辅助治疗研究能否证实长期临床获益") is False
    assert _is_indication_piece("适用于表皮生长因子受体2（HER2）阳性的复发或转移性乳腺癌患者") is True

    block = (
        "1、本品联合卡培他滨，适用于治疗表皮生长因子受体2（HER2）阳性、既往未接受或接受过曲妥珠单抗"
        "的复发或转移性乳腺癌患者。使用本品前患者应接受过蒽环类或紫杉类化疗。"
        "2、本品与曲妥珠单抗和多西他赛联合，适用于治疗表皮生长因子受体2（HER2）阳性、晚期阶段未接受过"
        "抗HER2治疗的复发或转移性乳腺癌患者。"
        "早期或局部晚期乳腺癌本品与曲妥珠单抗和多西他赛联合，适用于表皮生长因子受体2（HER2）阳性早期"
        "或局部晚期乳腺癌患者的新辅助治疗。"
        "本适应症是基于替代终点病理完全缓解率的提高给予的附条件批准。"
        "本适应症的完全批准将取决于正在开展的辅助治疗研究能否证实本品在早期或局部晚期乳腺癌患者中的"
        "长期临床获益。"
    )
    pieces = [
        piece
        for part in _split_numbered(re.sub(r"\s+", "", block))
        for labeled in _split_by_disease_label(part)
        for sub in _split_product_sentences(labeled)
        for piece in _split_slash_names(_split_long_labeled_part(sub))
        if _is_indication_piece(piece) and _short(piece)
    ]
    assert len(pieces) == 3
    assert not any("附条件批准" in p or p.startswith("本适应症") for p in pieces)
    assert any("新辅助治疗" in p for p in pieces)


def test_pdf_indications_skip_conditional_approval_boilerplate():
    """整条 PDF 路径也要过：构造一份带「说明书全部适应症」块的 PDF，
    抽出来的不能有「本适应症是基于…附条件批准」这种审批说明。"""
    import pymupdf

    from indication_regex import extract_indications_from_pdf

    body = (
        "说明书全部适应症/功能主治\n"
        "1、本品联合卡培他滨，适用于治疗表皮生长因子受体2（HER2）阳性、既往未接受或接受过曲妥珠单抗的"
        "复发或转移性乳腺癌患者。使用本品前患者应接受过蒽环类或紫杉类化疗。"
        "2、本品与曲妥珠单抗和多西他赛联合，适用于治疗表皮生长因子受体2（HER2）阳性、晚期阶段未接受过"
        "抗HER2治疗的复发或转移性乳腺癌患者。"
        "本适应症是基于替代终点病理完全缓解率的提高给予的附条件批准。"
        "本适应症的完全批准将取决于正在开展的辅助治疗研究能否证实长期临床获益。\n"
        "现行医保目录的医保支付范围\n"
        "1.表皮生长因子受体2(HER2)阳性的复发或转移性乳腺癌患者。\n"
    )
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(40, 40, 560, 780), body, fontname="china-s", fontsize=9)
    data = doc.tobytes()
    doc.close()

    rows = extract_indications_from_pdf(data)
    assert rows, "PDF 路径没抽出适应症"
    assert not any("附条件批准" in r["indication_full"] or "本适应症" in r["indication_full"]
                   for r in rows)
    assert any("乳腺癌" in r["indication_short"] for r in rows)


def test_pdf_indication_does_not_split_he_or_fibrosis():
    """「炎症和/或纤维化」是同一句，不能按斜杠切成两个适应症。"""
    import pymupdf

    from indication_regex import extract_indications_from_pdf

    body = (
        "说明书全部适应症/功能主治\n"
        "恩替卡韦适用于病毒复制活跃的慢性成人乙型肝炎的治疗，"
        "有血清ALT持续升高的证据或中度至重度炎症和/或纤维化的组织学证据。\n"
        "现行医保目录的医保支付范围\n"
        "限乙型肝炎。\n"
    )
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(40, 40, 560, 780), body, fontname="china-s", fontsize=9)
    data = doc.tobytes()
    doc.close()

    rows = extract_indications_from_pdf(data)
    assert len(rows) == 1
    assert "和/或纤维化" in rows[0]["indication_full"]
    assert rows[0]["indication_short"] != "纤维化"


def test_manufacturer_english_fullname_maps_to_chinese():
    """NMPA 详情页给的是英文全称，要归到中文厂家；赫赛汀 → 罗氏。"""
    from agent import normalize_manufacturer

    assert normalize_manufacturer("Roche Pharma (Schweiz) AG") == "罗氏"
    assert normalize_manufacturer("Genentech Inc.") == "罗氏"
    assert normalize_manufacturer("pfizer italia") == "辉瑞"
    assert normalize_manufacturer("Novartis Pharma Schweiz AG") == "诺华"
    # 奈拉替尼原研（贺俪安）的登记生产厂商是 Excella，按业务口径归到皮尔法伯
    assert normalize_manufacturer("Excella GmbH & Co. KG") == "皮尔法伯"
    # 中文厂家还是原来的简化规则
    assert normalize_manufacturer("上海复宏汉霖生物医药有限公司") == "上海复宏汉霖生物医药"


def test_canonical_drug_name_fixes_variant_characters():
    """PDF 文本层带出来的部首/扩展A 异体字要纠回医保字典正字。"""
    from agent import canonical_drug_name

    assert canonical_drug_name("⻢来酸奈拉替尼片") == "马来酸奈拉替尼片"
    assert canonical_drug_name("哌柏西利㬵囊") == "哌柏西利胶囊"
    # 正字原样返回
    assert canonical_drug_name("注射用曲妥珠单抗") == "注射用曲妥珠单抗"
    # 字典里没有的药不乱改
    assert canonical_drug_name("某不存在的药片") == "某不存在的药片"


def test_canonical_name_never_swaps_two_real_drugs():
    """回归：以前「同长度差一个字就照字典改」把奥拉帕利改成了尼拉帕利。"""
    from agent import canonical_drug_name, variant_normalized_name

    assert canonical_drug_name("奥拉帕利") == "奥拉帕利"
    assert canonical_drug_name("尼拉帕利") == "尼拉帕利"
    assert canonical_drug_name("奥拉帕利片") == "奥拉帕利片"
    # 编码层归一仍然生效（只动部首补充码位）
    assert variant_normalized_name("⻢来酸奈拉替尼片") == "马来酸奈拉替尼片"


def test_lookup_nmpa_falls_back_to_variant_name(monkeypatch):
    """原名查不到才用归一化名再试，且只换搜索词、不改显示名。"""
    import agent

    calls = []

    def fake_lookup(name):
        calls.append(name)
        if name == "马来酸奈拉替尼片":
            return {"found": True, "product_name": "马来酸奈拉替尼片"}
        return {}

    monkeypatch.setattr(agent.nmpa_source, "lookup", fake_lookup)
    hit, used = agent._lookup_nmpa("⻢来酸奈拉替尼片")
    assert hit.get("found") is True
    assert used == "马来酸奈拉替尼片"
    assert calls == ["⻢来酸奈拉替尼片", "马来酸奈拉替尼片"]


def test_overseas_indications_need_evidence(monkeypatch):
    """海外适应症必须有原文依据：别的药（ABILIFY）的适应症不能塞进哌柏西利。"""
    import agent

    prod = {
        "generic_name": "哌柏西利胶囊", "brand_name": "爱博新",
        "indications": [{"indication_short": "乳腺癌", "indication_full": "乳腺癌",
                         "approval_country": "中国", "approval_date": ""}],
    }
    hits = [
        {"title": "爱博新 (哌柏西利)",
         "content": "本品适用于局部晚期或转移性乳腺癌；另有胃癌适应症（2018年7月获批）"},
        {"title": "ABILIFY (aripiprazole)", "content": "Schizophrenia; Tourette's disorder"},
    ]
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: [])
    # 资料过滤：只留后面那条真的提到哌柏西利/爱博新的
    kept = agent._hits_about_drug(prod, hits)
    assert len(kept) == 1 and "爱博新" in kept[0]["title"]

    overseas = type("OverseasResult", (), {"overseas_indications": [
        {"brand_name": "ABILIFY", "country": "美国", "indication_short": "精神分裂症",
         "approval_date": "2016-08-18"},
        {"brand_name": "爱博新", "country": "美国", "indication_short": "乳腺癌",
         "approval_date": "2018-07"},
        {"brand_name": "爱博新", "country": "美国", "indication_short": "胃癌",
         "approval_date": "2018-07"},
    ]})()
    agent._apply_overseas_indications(prod, overseas, kept, set(), "爱博新")

    shorts = [i["indication_short"] for i in prod["indications"]]
    # 精神分裂症：资料里没有 → 丢；乳腺癌：已是中国适应症 → 丢
    assert "精神分裂症" not in shorts
    assert shorts.count("乳腺癌") == 1
    # 胃癌原文里有、且没过 → 收，日期也在原文里 → 留
    added = [i for i in prod["indications"] if i["indication_short"] == "胃癌"]
    assert added and added[0]["approval_country"] == "美国"
    assert added[0]["approval_date"] == "2018-07"


def test_brand_must_really_belong_to_generic(monkeypatch):
    """商品名校验要问「它是哪个通用名的」，不能问「它是不是 X 的商品名」。"""
    import agent

    monkeypatch.setattr(agent, "_official_brand_names", lambda generic: set())
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: [
        {"title": "氟唑帕利胶囊（艾瑞颐）", "content": "氟唑帕利胶囊（商品名：艾瑞颐）说明书"}])
    monkeypatch.setattr(agent, "_call_llm", lambda prompt, cls, **kw: cls(
        generic_name="氟唑帕利胶囊", evidence="氟唑帕利胶囊（商品名：艾瑞颐）说明书"))

    # 奥拉帕利 查出了 氟唑帕利 的品牌 → 必须判 false
    assert agent._brand_matches_generic("奥拉帕利片", "艾瑞颐") is False

    # 真属于本药的品牌 → true
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: [
        {"title": "利普卓", "content": "奥拉帕利片（商品名：利普卓）说明书"}])
    monkeypatch.setattr(agent, "_call_llm", lambda prompt, cls, **kw: cls(
        generic_name="奥拉帕利片", evidence="奥拉帕利片（商品名：利普卓）说明书"))
    assert agent._brand_matches_generic("奥拉帕利片", "利普卓") is True

    # NMPA 官方记录里有这个商品名 → 直接通过，不再问大模型
    monkeypatch.setattr(agent, "_official_brand_names", lambda generic: {"汉曲优"})
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("官方已有商品名时不该再网搜")))
    assert agent._brand_matches_generic("注射用曲妥珠单抗", "汉曲优") is True


def test_vendor_manual_identity_and_matching(monkeypatch):
    """官网 PDF 说明书：靠内文的「通用名/商品名/企业名称」认厂家，认错就不收。"""
    from agent import _pdf_identity, _vendor_manual_matches

    text = ("【药品名称】通用名称：马来酸奈拉替尼片 商品名称：汉奈佳 "
            "英文名称：Neratinib Maleate Tablets\n"
            "【生产企业】企业名称：上海复宏汉霖生物医药有限公司")
    ident = _pdf_identity(text)
    assert ident["generic"] == "马来酸奈拉替尼片"
    assert ident["brand"] == "汉奈佳"
    assert "复宏汉霖" in ident["company"]

    prod = {"generic_name": "马来酸奈拉替尼片", "brand_name": "汉奈佳", "manufacturer": "复宏汉霖"}
    assert _vendor_manual_matches(prod, ident) is True
    # 厂家对不上（Pierre Fabre 的说明书不能贴给复宏汉霖那行）
    assert _vendor_manual_matches(prod, dict(ident, company="Pierre Fabre Médicament")) is False
    # 药名对不上（尼拉帕利的说明书不能贴给奈拉替尼）
    assert _vendor_manual_matches(prod, dict(ident, generic="甲苯磺酸尼拉帕利胶囊")) is False
    # 本行没有商品名时，只要求厂家 + 通用名对得上
    assert _vendor_manual_matches(dict(prod, brand_name=""), ident) is True


def test_vendor_manual_saved_locally(monkeypatch, tmp_path):
    """官网 PDF 存到本地，返回 /manual/v<hash>（前端点开就是这份文件）。"""
    import agent

    monkeypatch.setattr(agent.cde_source, "MANUAL_DIR", str(tmp_path))
    url = "https://www.henlius.com/upload/汉奈佳.pdf"
    rel = agent._save_vendor_manual(url, b"%PDF-1.4 test")
    assert rel.startswith("/manual/v") and len(rel) == len("/manual/v") + 32
    saved = tmp_path / (rel.rsplit("/", 1)[-1] + ".pdf")
    assert saved.is_file() and saved.read_bytes() == b"%PDF-1.4 test"
    # 同一 URL 重复保存不会写出第二份
    assert agent._save_vendor_manual(url, b"%PDF-1.4 test") == rel
    assert len(list(tmp_path.glob("*.pdf"))) == 1


def test_vendor_manual_domain_fallback():
    """PDF 内文没印企业名称时，用域名认厂家（pierre-fabre.com ↔ 皮尔法伯）。"""
    from agent import _domain_matches_manufacturer, _vendor_manual_matches

    prod = {"generic_name": "马来酸奈拉替尼片", "brand_name": "贺俪安", "manufacturer": "皮尔法伯"}
    ident = {"generic": "马来酸奈拉替尼片", "brand": "贺俪安®，NERLYNX®", "company": ""}
    url = "https://static.pierre-fabre.com/corpo/sites/x/%E8%AF%B4%E6%98%8E%E4%B9%A6.pdf"
    assert _domain_matches_manufacturer(url, "皮尔法伯") is True
    assert _vendor_manual_matches(prod, ident, url) is True
    # 域名对不上、内文又没企业名 → 不能收
    assert _vendor_manual_matches(prod, ident, "https://www.example.com/a.pdf") is False
    # 内文写了别家企业 → 域名对也不收
    assert _vendor_manual_matches(prod, dict(ident, company="上海复宏汉霖生物医药有限公司"), url) is False


def _make_manual_pdf(body: str) -> bytes:
    """造一份标准格式说明书 PDF（【适应症】/【用法用量】/【生产企业】）。"""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(40, 40, 560, 780), body, fontname="china-s", fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data


def test_manual_pdf_indications_and_dosage():
    """厂家官网说明书走【适应症】章节抽病名，不再靠医保局 PDF 的那个标记。"""
    from indication_regex import extract_dosage_from_manual_pdf, extract_indications_from_manual_pdf

    pdf = _make_manual_pdf(
        "【药品名称】通用名称：马来酸奈拉替尼片\n"
        "【适应症】1、本品联合卡培他滨，适用于治疗表皮生长因子受体2（HER2）阳性的复发或转移性乳腺癌患者。"
        "2、本品适用于HER2阳性的早期乳腺癌成年患者，在接受含曲妥珠单抗辅助治疗之后的强化辅助治疗。\n"
        "【用法用量】推荐剂量为每次40mg，每日一次，随餐服用。\n"
        "【生产企业】企业名称：药源生物科技（启东）有限公司\n"
    )
    indications = extract_indications_from_manual_pdf(pdf)
    shorts = [i["indication_short"] for i in indications]
    assert len(indications) >= 2
    assert all("乳腺癌" in s for s in shorts)
    assert "乳腺癌" in extract_dosage_from_manual_pdf(pdf) or extract_dosage_from_manual_pdf(pdf)


def test_manual_pdf_handles_underlined_titles_without_colon():
    """CDE 说明书常把病名单独一行、不加冒号；不能把下面的管理说明也塞进适应症。"""
    from indication_regex import extract_indications_from_manual_pdf

    pdf = _make_manual_pdf(
        "【适应症】\n"
        "HIV-1 感染\n"
        "富马酸替诺福韦二吡呋酯适用于与其他抗逆转录病毒药物联用，治疗成人HIV-1感染。\n"
        "使用富马酸替诺福韦二吡呋酯开始治疗HIV-1感染时，应考虑以下几点：\n"
        "富马酸替诺福韦二吡呋酯不应与含有替诺福韦的固定剂量复方制剂联用，包括：\n"
        "依非韦伦/恩曲他滨/富马酸替诺福韦二吡呋酯；\n"
        "慢性乙型肝炎\n"
        "富马酸替诺福韦二吡呋酯适用于治疗慢性乙肝成人和≥12岁的儿童患者。\n"
        "在开始使用富马酸替诺福韦二吡呋酯治疗HBV感染时，应考虑到以下要点：\n"
    )
    indications = extract_indications_from_manual_pdf(pdf)
    assert len(indications) == 2
    assert [i["indication_short"] for i in indications] == ["HIV-1感染", "慢性乙型肝炎"]
    assert all("应考虑" not in i["indication_full"] for i in indications)
    assert "与其他抗逆转录病毒药物联用" in indications[0]["indication_full"]


def test_legacy_drug_builds_from_nmpa_then_manual(monkeypatch):
    """老药线：NMPA 建档（原研 + 境内厂家）→ 官网说明书解析适应症 → 其余留空。"""
    import agent

    monkeypatch.setattr(agent.nmpa_source, "lookup", lambda name: {
        "found": True, "scope": "境外生产药品", "reg_no": "国药准字HJ20200009",
        "product_name": "马来酸奈拉替尼片", "brand_name": "贺俪安",
        "holder": "Excella GmbH & Co. KG", "manufacturer": "Excella GmbH & Co. KG",
        "dosage_form": "片剂", "specification": "40mg", "country": "德国",
    })
    monkeypatch.setattr(agent.nmpa_source, "list_domestic", lambda name, max_details=5: {
        "total": 1,
        "rows": [{"manufacturer": "药源生物科技（启东）有限公司", "brand_name": "",
                  "year": 2024, "dosage_form": "片剂", "specification": "40mg",
                  "reg_no": "国药准字H20244222", "scope": "境内生产药品"}],
    })
    manual = _make_manual_pdf(
        "【药品名称】通用名称：马来酸奈拉替尼片\n"
        "【适应症】本品适用于HER2阳性的早期乳腺癌成年患者。\n"
        "【用法用量】每次40mg，每日一次。\n"
        "【生产企业】企业名称：药源生物科技（启东）有限公司\n"
    )

    def _fake_vendor(prod):
        if "药源" in str(prod.get("manufacturer") or ""):
            return "/manual/vtest", {"generic": "马来酸奈拉替尼片", "brand": "",
                                     "company": "药源生物科技（启东）有限公司"}, manual
        return "", {}, b""

    monkeypatch.setattr(agent, "_fetch_vendor_manual", _fake_vendor)
    monkeypatch.setattr(agent, "_supplement_public_sources", lambda products: 0)
    # 原研上市时间那步会走目录集/网搜，测试里挡掉
    monkeypatch.setattr(agent.catalog_source, "lookup", lambda *a, **k: {})
    monkeypatch.setattr(agent, "_lookup_listing_date", lambda *a, **k: ("", ""))
    data = agent._fetch_legacy_drug("马来酸奈拉替尼片", normalize=False)
    products = data["products"]
    assert len(products) == 2                       # 原研 + 境内 1 家
    originator = products[0]
    generics = products[1]
    assert originator["brand_name"] == "贺俪安"
    assert originator["origin_type"] == "原研" and originator["origin_region"] == "进口"
    # 原研行没拿到说明书 → 适应症留空（不退回网搜）
    assert originator["indications"] == []
    # 境内那家拿到了说明书 → 适应症从说明书解析
    assert generics["manual_url"] == "/manual/vtest"
    assert generics["indications"] and "乳腺癌" in generics["indications"][0]["indication_short"]
    assert generics["indications"][0]["dosage_full"].startswith("每次40mg")


def test_legacy_drug_many_domestic_takes_earliest_three(monkeypatch):
    """老药境内超过 10 家也不能跳过列表，只留批准年份最早的 3 家仿制。"""
    import agent

    nmpa = {
        "found": True, "scope": "境内生产药品", "reg_category": "化药1.1类",
        "reg_no": "国药准字H20050803", "product_name": "阿德福韦酯片",
        "brand_name": "代丁", "manufacturer": "天津药物研究院药业有限责任公司",
        "dosage_form": "片剂", "specification": "10mg", "search_total": 36,
    }
    monkeypatch.setattr(agent, "_lookup_nmpa", lambda name: (nmpa, name))
    rows = [
        {"manufacturer": "天津药物研究院药业有限责任公司", "brand_name": "代丁",
         "year": 2005, "reg_no": "国药准字H20050803", "dosage_form": "片剂",
         "specification": "10mg", "reg_category": "化药1.1类", "scope": "境内生产药品"},
        {"manufacturer": "山东辰龙药业有限公司", "brand_name": "", "year": 2006,
         "reg_no": "国药准字H20080033", "dosage_form": "片剂",
         "specification": "10mg", "reg_category": "", "scope": "境内生产药品"},
        {"manufacturer": "湖南湘雅制药有限公司", "brand_name": "", "year": 2007,
         "reg_no": "国药准字H20090001", "dosage_form": "片剂",
         "specification": "10mg", "reg_category": "", "scope": "境内生产药品"},
        {"manufacturer": "四川美大康华康药业有限公司", "brand_name": "", "year": 2008,
         "reg_no": "国药准字H20100001", "dosage_form": "片剂",
         "specification": "10mg", "reg_category": "", "scope": "境内生产药品"},
        {"manufacturer": "江苏吴中医药集团有限公司", "brand_name": "", "year": 2009,
         "reg_no": "国药准字H20110001", "dosage_form": "片剂",
         "specification": "10mg", "reg_category": "", "scope": "境内生产药品"},
        {"manufacturer": "河南康达制药有限公司", "brand_name": "", "year": 2010,
         "reg_no": "国药准字H20120001", "dosage_form": "片剂",
         "specification": "10mg", "reg_category": "", "scope": "境内生产药品"},
        {"manufacturer": "乐声药业石家庄有限公司", "brand_name": "", "year": 2011,
         "reg_no": "国药准字H20130001", "dosage_form": "片剂",
         "specification": "10mg", "reg_category": "", "scope": "境内生产药品"},
    ]
    monkeypatch.setattr(agent.nmpa_source, "list_domestic", lambda name, max_details=5: {
        "total": 36, "rows": rows[:max_details], "search_total": 36})

    def fake_infer(products):
        for i, prod in enumerate(products):
            if not prod.get("origin_type"):
                prod["origin_type"] = "原研" if i == 0 else "仿制"

    monkeypatch.setattr(agent, "_infer_origin_types", fake_infer)
    for name in (
        "_apply_nmpa_origin_preliminary", "_fill_manual_from_pdf",
        "_supplement_public_sources", "_fill_from_dxy_list", "_fill_brand_from_metadata",
        "_enrich_generic_manuals", "_fill_legacy_listing_date",
        "_fill_missing_approval_dates", "_regex_short_cleanup",
        "_normalize_indication_outputs",
    ):
        monkeypatch.setattr(agent, name, lambda *a, **k: None)

    data = agent._fetch_legacy_drug("阿德福韦酯片", normalize=False)
    assert data["generics_total"] == 36 and data["generics_added"] == 3
    assert len(data["products"]) == 4
    assert "天津药物研究院" in data["products"][0]["manufacturer"]
    kept = [p["manufacturer"] for p in data["products"][1:]]
    assert "山东辰龙" in kept[0] and "湖南湘雅" in kept[1] and "四川美大康" in kept[2]


def test_old_drug_rule_requires_all_three_and_keeps_three_generics():
    import agent

    nmpa = {"reg_no": "国药准字H19990101", "found": True}
    products = [
        {
            "generic_name": "测试药", "manufacturer": f"厂家{i}",
            "origin_type": "仿制", "_from_nmpa": True,
            "china_approval_date": f"{1999 + i}年",
        }
        for i in range(5)
    ]
    assert agent._apply_old_drug_rule(products, nmpa, 10) is True
    assert len(products) == 3
    assert all(p["data_note"] == agent._NOTE_OLD_DRUG for p in products)

    products2 = [
        {
            "generic_name": "测试药", "manufacturer": f"厂家{i}",
            "origin_type": "仿制", "_from_nmpa": True,
            "china_approval_date": f"{1999 + i}年",
        }
        for i in range(5)
    ]
    assert agent._apply_old_drug_rule(products2, nmpa, 9) is False
    assert len(products2) == 5


def test_flatten_keeps_rows_without_indications():
    """老药线说明书没拿到时，产品行要照常出（适应症留空），不能变成「未查到」。"""
    from main import flatten_to_rows

    data = {
        "generic_name": "注射用曲妥珠单抗", "drug_type": "生物药",
        "fetch_time": "2026-12-14",
        "products": [{
            "generic_name": "注射用曲妥珠单抗", "brand_name": "赫赛汀", "manufacturer": "罗氏",
            "origin_type": "原研", "origin_region": "进口", "dosage_form": "注射剂",
            "specification": "440mg", "china_approval_date": "", "indications": [],
        }],
    }
    rows = flatten_to_rows(data)
    assert len(rows) == 1
    assert rows[0]["generic_name"] == "注射用曲妥珠单抗"
    assert rows[0]["brand_name"] == "赫赛汀"
    assert rows[0]["indication_short"] == ""
    # 能建档就说明中国有批件，获批国家不能空着
    assert rows[0]["approval_country"] == "中国"


def test_vendor_candidates_filter_and_order():
    """先筛后下：标题不含药名的不要、HTML 不要、官网域名排前面。"""
    from agent import _vendor_candidates

    prod = {"generic_name": "注射用曲妥珠单抗", "brand_name": "赫赛汀", "manufacturer": "罗氏"}
    results = [
        {"url": "https://www.ema.europa.eu/herceptin-epar.pdf", "title": "Herceptin EPAR"},
        {"url": "https://assets.roche.com/a/zhusheyongqutuozhudankang.pdf",
         "title": "注射用曲妥珠单抗说明书 - Roche"},
        {"url": "https://example.com/other.pdf", "title": "无关文档"},
        {"url": "https://assets.roche.com/b/b.pdf", "title": ""},
        {"url": "https://assets.roche.com/c/page.html", "title": "注射用曲妥珠单抗"},
    ]
    urls = [item["url"] for item in _vendor_candidates(prod, results)]
    assert "https://example.com/other.pdf" not in urls          # 标题没有药名
    assert "https://assets.roche.com/c/page.html" not in urls   # 不是 PDF
    assert urls[0].startswith("https://assets.roche.com/a/")    # 官网域名排最前
    assert "https://assets.roche.com/b/b.pdf" in urls           # 标题为空时保留


def test_vendor_cached_pdf_reuse(monkeypatch, tmp_path):
    """同一个 URL 存过就读本地，不重复下载。"""
    import agent

    monkeypatch.setattr(agent.cde_source, "MANUAL_DIR", str(tmp_path))
    url = "https://assets.roche.com/x.pdf"
    assert agent._cached_vendor_pdf(url) is None
    rel = agent._save_vendor_manual(url, b"%PDF-1.7 demo")
    assert rel.startswith("/manual/v")
    assert agent._cached_vendor_pdf(url) == b"%PDF-1.7 demo"


def test_generics_keep_real_indications_when_same_as_originator(monkeypatch):
    """仿制适应症和原研一致时保留真实适应症；没有自己说明书不假设一致。"""
    import agent

    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: None)
    originator = {
        "generic_name": "注射用曲妥珠单抗", "origin_type": "原研", "brand_name": "赫赛汀",
        "manufacturer": "罗氏", "manual_url": "/manual/v1",
        "indications": [
            {"indication_short": "转移性乳腺癌", "indication_full": "转移性乳腺癌",
             "approval_country": "中国", "approval_date": ""},
            {"indication_short": "早期乳腺癌", "indication_full": "早期乳腺癌",
             "approval_country": "中国", "approval_date": ""},
        ],
    }
    no_manual = {"generic_name": "注射用曲妥珠单抗", "origin_type": "仿制", "brand_name": "安曲妥",
                 "manufacturer": "齐鲁", "manual_url": "", "indications": []}
    same = {"generic_name": "注射用曲妥珠单抗", "origin_type": "仿制", "brand_name": "汉曲优",
            "manufacturer": "复宏汉霖", "manual_url": "/manual/v2",
            "indications": [dict(ind) for ind in originator["indications"]]}
    different = {"generic_name": "注射用曲妥珠单抗", "origin_type": "仿制", "brand_name": "少适应症",
                 "manufacturer": "某家", "manual_url": "/manual/v3",
                 "indications": [originator["indications"][0]]}
    products = [originator, no_manual, same, different]
    agent._enrich_generic_manuals(products)

    assert no_manual["indications"] == []
    # 没有自己的说明书 → 不挂原研的链接
    assert no_manual["manual_url"] == ""
    assert "待核实" in no_manual["data_note"]
    # 自己有说明书、适应症和原研一样 → 保留真实适应症和链接
    assert len(same["indications"]) == 2
    assert same["indications"][0]["indication_short"] == "转移性乳腺癌"
    assert same["manual_url"] == "/manual/v2"
    assert same["data_note"] == "与原研药一致"
    # 适应症不一样的（生物类似药减适应症）→ 保留自己的
    assert len(different["indications"]) == 1
    assert different["indications"][0]["indication_short"] == "转移性乳腺癌"


def test_generics_can_use_cde_manual_link(monkeypatch):
    """目录集/CDE 有说明书就用它的链接；没有就不挂。"""
    import agent

    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda generic, mfr: {
        "pdf_rel": "/manual/cde123", "detail_url": "http://x", "local_path": ""})
    originator = {"generic_name": "某药", "origin_type": "原研", "manual_url": "/manual/v1",
                  "indications": [{"indication_short": "乳腺癌", "indication_full": "乳腺癌",
                                   "approval_country": "中国"}]}
    generic = {"generic_name": "某药", "origin_type": "仿制", "manufacturer": "某厂",
               "manual_url": "", "indications": []}
    agent._enrich_generic_manuals([originator, generic])
    assert generic["manual_url"] == "/manual/cde123"
    assert generic["indications"] == []
    assert "待核实" in generic["data_note"]


def test_legacy_listing_date_from_catalog_then_web(monkeypatch):
    """原研上市时间：目录集优先，其次网搜（带备注），都没有就留空。"""
    import agent

    products = [{"generic_name": "注射用曲妥珠单抗", "origin_type": "原研",
                 "brand_name": "赫赛汀", "china_approval_date": ""}]
    monkeypatch.setattr(agent.catalog_source, "lookup", lambda *a, **k: {"approve_date": "2015-03-01"})
    agent._fill_legacy_listing_date(products)
    assert products[0]["china_approval_date"] == "不晚于2015年"
    assert not products[0].get("data_note")

    products[0]["china_approval_date"] = ""
    monkeypatch.setattr(agent.catalog_source, "lookup", lambda *a, **k: {})
    monkeypatch.setattr(agent, "_lookup_listing_date", lambda *a, **k: ("2002", "http://x"))
    agent._fill_legacy_listing_date(products)
    assert products[0]["china_approval_date"] == "2002"
    assert products[0]["data_note"] == agent._NOTE_LISTING_APPROX


def test_nmpa_alpha_suffix_matches_same_generic():
    """「注射用奥马珠单抗α」是奥马珠单抗的生物类似药条目，要能算进同一个通用名。"""
    from nmpa_source import _same_product_name

    assert _same_product_name("注射用奥马珠单抗α", "奥马珠单抗") is True
    assert _same_product_name("注射用奥马珠单抗", "注射用奥马珠单抗") is True
    assert _same_product_name("注射用异环磷酰胺", "环磷酰胺") is False
    assert _same_product_name("注射用曲妥珠单抗", "曲妥珠单抗") is True


def test_enrich_official_does_not_touch_nmpa_rows(monkeypatch):
    """_enrich_official 不能把 NMPA 建档的仿制行改写成原研（奈拉替尼 4 家仿制就是这样消失的）。"""
    import agent

    monkeypatch.setattr(agent.nmpa_source, "lookup", lambda name: {
        "found": True, "scope": "境外生产药品", "product_name": "马来酸奈拉替尼片",
        "brand_name": "贺俪安", "holder": "皮尔法伯", "manufacturer": "皮尔法伯",
        "dosage_form": "片剂", "specification": "40mg",
    })
    monkeypatch.setattr(agent.catalog_source, "lookup", lambda *a, **k: {})
    products = [
        {"generic_name": "马来酸奈拉替尼片", "brand_name": "", "manufacturer": "药源生物科技",
         "origin_type": "仿制", "origin_region": "国产", "_from_nmpa": True, "indications": []},
        {"generic_name": "马来酸奈拉替尼片", "brand_name": "贺俪安", "manufacturer": "皮尔法伯",
         "origin_type": "原研", "origin_region": "进口", "nhsa_pdf_url": "http://x", "indications": []},
    ]
    agent._enrich_official(products)
    agent._merge_duplicate_products(products)
    assert len(products) == 2
    assert products[0]["manufacturer"] == "药源生物科技"
    assert products[0]["origin_type"] == "仿制"


def test_same_generic_ignores_dosage_form():
    from agent import _same_generic

    assert _same_generic("奥拉帕利片", "奥拉帕利") is True
    assert _same_generic("甲苯磺酸尼拉帕利胶囊", "尼拉帕利") is True
    assert _same_generic("奥拉帕利片", "氟唑帕利胶囊") is False


def test_generic_rows_survive_web_dedupe():
    official = {
        "generic_name": "阿达木单抗注射液", "indication_short": "类风湿关节炎",
        "indication_full": "类风湿关节炎", "origin_type": "原研",
        "nhsa_pdf_url": "http://x/a.pdf",
    }
    generic = {
        "generic_name": "阿达木单抗注射液", "indication_short": "类风湿关节炎",
        "indication_full": "类风湿关节炎", "origin_type": "仿制", "manufacturer": "海正博锐",
        "nhsa_pdf_url": "",
    }
    rows = [official, generic]
    assert len(main._drop_web_covered_rows(rows)) == 2
    assert len(main._drop_web_full_text_duplicates(rows)) == 2


def test_approved_time_not_changed_by_later_edit(client):
    import time
    from db import SessionLocal
    from models import Drug

    payload = {
        "generic_name": "PYTEST_TIME_DRUG", "brand_name": "品牌", "manufacturer": "厂家",
        "indication_short": "测试适应症", "indication_full": "测试适应症",
    }
    try:
        draft = client.post("/drugs/draft", json=payload).json()
        approved = client.post(f"/drugs/{draft['id']}/approve").json()
        approved_time = approved["updated_at"]
        time.sleep(1.1)
        edited = client.patch(f"/drugs/{draft['id']}", json={"packaging_spec": "10支/盒"}).json()
        assert edited["updated_at"] == approved_time
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name == "PYTEST_TIME_DRUG").delete()
            s.commit()


def test_split_drug_names_batch():
    raw = ("替雷利珠单抗 信迪利单抗 卡瑞利珠单抗 特瑞普利单抗 帕博利珠单抗 阿替利珠单抗 "
           "度伐利尤单抗 纳武利尤单抗 卡度尼利单抗 斯鲁利单抗 依沃西单抗 贝莫苏拜单抗 "
           "阿得贝利单抗 恩沃利单抗 普特利单抗 索卡佐利单抗 舒格利单抗 瑞拉芙普α注射液 "
           "派安普利单抗 赛帕利单抗 恩朗苏拜单抗 菲诺利单抗")
    names = main.split_drug_names(raw)
    assert len(names) == 22
    assert names[0] == "替雷利珠单抗"
    assert names[-1] == "菲诺利单抗"
    assert "瑞拉芙普α注射液" in names
    # 各种分隔符都要能切开（单字符会被当成无效药名丢掉，所以用真实药名）
    assert main.split_drug_names("阿司匹林，布洛芬、对乙酰氨基酚;二甲双胍\n胰岛素") == [
        "阿司匹林", "布洛芬", "对乙酰氨基酚", "二甲双胍", "胰岛素"]


def test_generic_headings_stay_one_row_each():
    from indication_regex import _split_numbered, _short

    block = ("非小细胞肺癌：1.【联合治疗】：①本品联合培美曲塞和卡铂用于转移性非鳞状非小细胞肺癌；"
             "②本品联合紫杉醇和卡铂用于转移性鳞状非小细胞肺癌。"
             "2.【单药治疗】：本品用于Ⅲ期非小细胞肺癌的治疗。结外NK/T细胞淋巴瘤：本品单药治疗。")
    parts = _split_numbered(block)
    assert len(parts) == 3
    assert [_short(p) for p in parts] == ["非小细胞肺癌", "非小细胞肺癌", "结外NK/T细胞淋巴瘤"]
    assert "①" in parts[0] and "②" in parts[0]
    assert "【联合治疗】" in parts[0] and "【单药治疗】" in parts[1]


def test_short_handles_lupus_and_igan():
    from indication_regex import _short

    sle = ("1.系统性红斑狼疮：本品与常规治疗联合，适用于在常规治疗基础上仍具有高疾病活动"
           "（例如：抗ds-DNA抗体阳性及低补体、SELENA-SLEDAI评分≥8）的活动性、自身抗体阳性的"
           "系统性红斑狼疮（SLE）成年患者。")
    assert _short(sle) == "系统性红斑狼疮"

    igan = "适用于降低存在疾病进展风险的原发性免疫球蛋白A肾病（IgAN）成人患者的蛋白尿。"
    assert _short(igan) == "原发性免疫球蛋白A肾病"

    # 同批 PDF 里另外三条不能被改坏
    assert _short("2.类风湿关节炎：本品与甲氨蝶呤联合，用于对甲氨蝶呤疗效不佳的中、重度活动性类风湿关节炎成人患者。") == "类风湿关节炎"
    assert _short("3.全身型重症肌无力：本品与常规治疗药物联合，用于治疗抗乙酰胆碱受体（AChR）抗体阳性的成人全身型重症肌无力（gMG）患者。") == "全身型重症肌无力"
    assert _short("4.干燥综合征（干燥病）：适用于接受常规治疗基础上，活动性（ESSDAI≥5分）的干燥综合征（干燥病）成人患者。") == "干燥综合征"


def test_save_rows_updates_existing_draft_by_full_text():
    import main
    from db import SessionLocal
    from models import Drug

    generic = "PYTEST_DRAFT_MERGE"
    base = {
        "generic_name": generic,
        "brand_name": "测试品牌",
        "manufacturer": "测试厂家",
        "dosage_form": "注射剂",
        "specification": "",
        "indication_full": "适用于降低存在疾病进展风险的原发性免疫球蛋白A肾病（IgAN）成人患者的蛋白尿。",
        "approval_country": "中国",
        "status": "DRAFT",
    }
    try:
        main._save_rows(generic, [{**base, "indication_short": "疾病", "indication_subtype": "降低存在疾病"}])
        main._save_rows(generic, [{**base, "indication_short": "原发性免疫球蛋白A肾病", "indication_subtype": ""}])
        main._save_rows(generic, [{**base, "indication_short": "原发性免疫球蛋白A肾病", "indication_subtype": ""}])
        with SessionLocal() as s:
            rows = s.query(Drug).filter(Drug.generic_name == generic).all()
            assert len(rows) == 1, [r.indication_short for r in rows]
            assert rows[0].indication_short == "原发性免疫球蛋白A肾病"
            assert rows[0].indication_subtype == ""
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name == generic).delete()
            s.commit()


def test_auth_requires_login():
    from fastapi.testclient import TestClient

    c = TestClient(main.app)
    assert c.get("/drugs").status_code == 401
    me = c.get("/auth/me")
    assert me.status_code == 200
    assert me.json()["authenticated"] is False


def test_admin_can_create_user_and_user_cannot_admin(client):
    from fastapi.testclient import TestClient
    from db import SessionLocal
    from models import AuditLog, User, UserSession

    username = "测试圆圆"
    password = "pytest-pass-123"
    with SessionLocal() as s:
        ids = [u.id for u in s.query(User).filter(User.username == username).all()]
        if ids:
            s.query(UserSession).filter(UserSession.user_id.in_(ids)).delete(synchronize_session=False)
        s.query(User).filter(User.username == username).delete(synchronize_session=False)
        s.query(AuditLog).filter(AuditLog.username == username).delete(synchronize_session=False)
        s.commit()

    created = client.post("/admin/users", json={
        "username": username, "password": password, "role": "user",
    })
    assert created.status_code == 200, created.text
    uid = created.json()["id"]
    try:
        c = TestClient(main.app)
        login = c.post("/auth/login", json={"username": username, "password": password})
        assert login.status_code == 200, login.text
        assert login.json()["user"]["role"] == "user"
        csrf = login.json()["csrf_token"]
        # 初始密码未改时，业务接口应被拦住
        assert c.get("/drugs").status_code == 403
        changed = c.post("/auth/change-password", headers={"X-CSRF-Token": csrf}, json={
            "old_password": password, "new_password": "pytest-pass-456",
        })
        assert changed.status_code == 200, changed.text
        assert c.get("/drugs").status_code == 200
        assert c.get("/admin/stats").status_code == 403
        # 没有 CSRF 头的写请求应被拒绝
        assert c.post("/drugs", json={"generic_name": "PYTEST_CSRF"}).status_code == 403
    finally:
        with SessionLocal() as s:
            s.query(UserSession).filter(UserSession.user_id == uid).delete(synchronize_session=False)
            s.query(User).filter(User.id == uid).delete(synchronize_session=False)
            s.query(AuditLog).filter(AuditLog.username == username).delete(synchronize_session=False)
            s.commit()


def test_admin_stats_and_audit(client):
    stats = client.get("/admin/stats?days=2")
    assert stats.status_code == 200, stats.text
    data = stats.json()
    assert "today" in data and "daily" in data and "periods" in data and "alerts" in data
    assert [item["days"] for item in data["periods"]] == [7, 30, 180]
    for period in data["periods"]:
        for key in (
            "active_users", "queries", "drug_queries", "disease_queries", "cost_cny",
            "manual_edit_fields", "approved_fields", "approved_records",
            "manual_correction_rate", "accuracy_rate",
        ):
            assert key in period
    for key in (
        "drug_queries", "disease_queries", "avg_drug_cost_cny", "avg_disease_cost_cny",
        "errors", "login_failed", "unauthorized", "login_abnormal",
    ):
        assert key in data["today"]
        assert key in data["daily"][0]
    audit = client.get("/admin/audit?limit=5")
    assert audit.status_code == 200, audit.text
    assert "items" in audit.json()


def test_admin_can_edit_locked_and_delete_but_user_cannot_delete_approved(client):
    import auth
    from db import SessionLocal
    from models import AuditLog, User, UserSession

    generic = "PYTEST_ADMIN_DELETE"
    username = "pytest_delete_user"
    password = "pytest-pass-123"
    uid = None
    try:
        row = client.post("/drugs", json={
            "generic_name": generic, "brand_name": "测试", "manufacturer": "测试厂家",
        }).json()
        patched = client.patch(f"/drugs/{row['id']}", json={
            "china_approval_date": "2020-01", "data_note": "测试备注",
        })
        assert patched.status_code == 200, patched.text
        assert patched.json()["china_approval_date"] == "2020-01"
        assert patched.json()["data_note"] == "测试备注"

        with SessionLocal() as s:
            user = auth.create_user(
                s, username, password, "user", must_change_password=False,
            )
            uid = user.id
        c = TestClient(main.app)
        login = c.post("/auth/login", json={"username": username, "password": password})
        assert login.status_code == 200, login.text
        c.headers.update({"X-CSRF-Token": login.json()["csrf_token"]})
        denied = c.delete(f"/drugs/{row['id']}")
        assert denied.status_code == 403
        assert "不能删除已入库" in denied.text

        deleted = client.delete(f"/drugs/{row['id']}")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["deleted"] == row["id"]
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name == generic).delete(synchronize_session=False)
            if uid:
                s.query(UserSession).filter(UserSession.user_id == uid).delete(synchronize_session=False)
                s.query(User).filter(User.id == uid).delete(synchronize_session=False)
            s.query(AuditLog).filter(AuditLog.username == username).delete(synchronize_session=False)
            s.commit()


def test_library_lookup_matches_generic_or_brand():
    from db import SessionLocal
    from models import Drug

    generic = "PYTEST_LIB_DRUG"
    brand = "测试商品名"
    with SessionLocal() as s:
        s.query(Drug).filter(Drug.generic_name == generic).delete()
        s.add(Drug(generic_name=generic, brand_name=brand, status="APPROVED"))
        s.commit()
    try:
        assert main._library_rows_for_query(generic)
        assert main._library_rows_for_query(brand)
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name == generic).delete()
            s.commit()


def test_library_lookup_core_prefix_returns_multiple_dosage_forms():
    from db import SessionLocal
    from models import Drug

    names = ["测试核心药软胶囊", "测试核心药氯化钠注射液"]
    with SessionLocal() as s:
        s.query(Drug).filter(Drug.generic_name.in_(names)).delete(synchronize_session=False)
        for name in names:
            s.add(Drug(generic_name=name, brand_name="", manufacturer="测试厂家", status="APPROVED"))
        s.commit()
    try:
        rows = main._library_rows_for_query("测试核心药")
        assert {r["generic_name"] for r in rows} == set(names)
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name.in_(names)).delete(synchronize_session=False)
            s.commit()


def test_existing_drug_update_detects_new_manufacturer_and_indication(monkeypatch):
    import agent
    from agent import WebPatchResult

    rows = [{
        "generic_name": "马来酸奈拉替尼片",
        "brand_name": "汉奈佳",
        "manufacturer": "皮尔法伯",
        "origin_type": "原研",
        "origin_region": "进口",
        "china_approval_date": "2020年",
        "dosage_form": "片剂",
        "specification": "40mg",
        "price_market": "",
        "manual_url": "/manual/vtest",
        "indication_short": "HER2阳性乳腺癌",
        "indication_full": "HER2阳性乳腺癌",
        "approval_country": "中国",
        "indication_approval_date": "2020-01",
    }]
    monkeypatch.setattr(agent.nmpa_source, "list_domestic", lambda *a, **k: {
        "total": 1,
        "rows": [{
            "manufacturer": "石药集团", "brand_name": "", "year": 2025,
            "dosage_form": "片剂", "specification": "40mg", "reg_category": "3类",
        }],
    })
    monkeypatch.setattr(agent.nmpa_source, "lookup", lambda *a, **k: {"found": False})
    monkeypatch.setattr(agent, "ds_search", lambda *a, **k: [{"title": "汉奈佳 最新在华获批", "content": "新适应症"}])
    monkeypatch.setattr(agent, "_call_llm", lambda *a, **k: WebPatchResult(indications=[
        {"indication_short": "新适应症", "indication_full": "新适应症", "approval_date": "2025-01"},
    ]))
    monkeypatch.setattr(agent, "_fill_manual_links", lambda products: None)
    monkeypatch.setattr(agent, "_enrich_market_price", lambda products: None)

    result = agent.update_existing_drug("马来酸奈拉替尼片", rows)
    products = result["products"]
    assert any(p["manufacturer"] == "石药" for p in products)
    assert any(any(i["indication_short"] == "新适应症" for i in p["indications"])
               for p in products if p.get("manufacturer") == "皮尔法伯")


def test_query_stream_existing_returns_cached_and_done(client, monkeypatch):
    row = {
        "id": 999999,
        "generic_name": "PYTEST_STREAM_DRUG",
        "brand_name": "测试商品",
        "manufacturer": "测试厂家",
        "origin_type": "原研",
        "origin_region": "进口",
        "china_approval_date": "2020年",
        "dosage_form": "片剂",
        "specification": "",
        "indication_short": "测试适应症",
        "indication_subtype": "",
        "indication_full": "测试适应症",
        "approval_country": "中国",
        "status": "APPROVED",
    }
    monkeypatch.setattr(main, "_library_rows_for_query", lambda name: [row])
    monkeypatch.setattr(main, "update_existing_drug", lambda *a, **k: {"products": []})
    response = client.get("/query/stream", params={"drug_names": "PYTEST_STREAM_DRUG"})
    assert response.status_code == 200, response.text
    assert "event: cached" in response.text
    assert "event: done" in response.text


def test_approve_rows_writes_approved_without_draft(client):
    from db import SessionLocal
    from models import Drug

    generic = "PYTEST_NO_DRAFT_DRUG"
    rows = [{
        "generic_name": generic, "brand_name": "测试品牌", "manufacturer": "测试厂家",
        "indication_short": "测试适应症", "indication_full": "测试适应症", "status": "DRAFT",
    }]
    try:
        res = client.post("/drugs/approve-rows", json={"rows": rows})
        assert res.status_code == 200, res.text
        data = res.json()
        assert data["approved"] == 1
        with SessionLocal() as s:
            row = s.query(Drug).filter(Drug.generic_name == generic).first()
            assert row is not None and row.status == "APPROVED"
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name == generic).delete()
            s.commit()


def test_delete_rows_bulk(client):
    from db import SessionLocal
    from models import Drug

    generics = ["PYTEST_BULK_DELETE_A", "PYTEST_BULK_DELETE_B"]
    ids = []
    try:
        for generic in generics:
            res = client.post("/drugs", json={
                "generic_name": generic,
                "brand_name": "", "manufacturer": "",
                "indication_short": "测试适应症", "indication_full": "测试适应症",
                "status": "DRAFT",
            })
            assert res.status_code == 200, res.text
            ids.append(res.json()["id"])

        result = client.post("/drugs/delete-rows", json={"ids": ids})
        assert result.status_code == 200, result.text
        assert result.json()["deleted"] == 2
        with SessionLocal() as s:
            assert s.query(Drug).filter(Drug.id.in_(ids)).count() == 0
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name.in_(generics)).delete(synchronize_session=False)
            s.commit()


def test_variant_normalized_name_uses_unicode_radical_table():
    from agent import variant_normalized_name

    assert variant_normalized_name("恩替卡⻙口服溶液") == "恩替卡韦口服溶液"
    assert variant_normalized_name("恩替卡⻢") == "恩替卡马"
    assert variant_normalized_name("㬵") == "胶"


def test_manual_supplement_uses_baike_as_last_indication_fallback(monkeypatch):
    import agent

    prod = {
        "generic_name": "测试药", "brand_name": "", "manufacturer": "测试厂家",
        "china_approval_date": "", "indications": [], "manual_url": "",
    }
    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {})
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: None)
    monkeypatch.setattr(agent.baike_source, "fetch_drug", lambda *a, **k: {
        "indications": ["肺癌"], "brand_cn": "测试商品", "china_approval_date": "2020-01",
    })
    monkeypatch.setattr(agent.ypk39_source, "fetch", lambda *a, **k: {
        "indications": "肝癌", "usage": "每日一次", "title": "测试商品",
        "manufacturer": "测试厂家", "manual_url": "/manual/vtest",
    })
    agent._supplement_public_sources([prod])
    assert prod["brand_name"] == "测试商品"
    assert prod["china_approval_date"] == "2020-01"
    assert [i["indication_short"] for i in prod["indications"]] == ["肺癌"]
    assert prod["manual_url"] == ""


def test_manual_supplement_keeps_baike_phrase_when_parser_cannot_split(monkeypatch):
    import agent

    prod = {
        "generic_name": "富马酸丙酚替诺福韦", "brand_name": "", "manufacturer": "测试厂家",
        "china_approval_date": "", "indications": [], "manual_url": "",
    }
    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {})
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: None)
    monkeypatch.setattr(agent.baike_source, "fetch_drug", lambda *a, **k: {
        "indications": ["慢性乙型肝炎病毒（HBV）感染的抗病毒治疗"],
    })
    monkeypatch.setattr(agent.ypk39_source, "fetch", lambda *a, **k: None)
    agent._supplement_public_sources([prod])
    assert [i["indication_short"] for i in prod["indications"]] == ["慢性乙型肝炎病毒感染"]
    assert prod["indications"][0]["indication_full"] == "慢性乙型肝炎病毒（HBV）感染的抗病毒治疗"


def test_manual_supplement_accepts_dxy_indications(monkeypatch):
    import agent

    prod = {
        "generic_name": "测试药", "brand_name": "", "manufacturer": "测试厂家",
        "china_approval_date": "", "indications": [], "manual_url": "",
    }
    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {})
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: {"url": "https://dxy.example/1"})
    monkeypatch.setattr(agent.dxy_source, "fetch", lambda *a, **k: {
        "indications": "艾滋病；乙型肝炎", "usage": "每日一次",
    })
    monkeypatch.setattr(agent.baike_source, "fetch_drug", lambda *a, **k: {})
    monkeypatch.setattr(agent.ypk39_source, "fetch", lambda *a, **k: None)
    agent._supplement_public_sources([prod])
    assert {i["indication_short"] for i in prod["indications"]} == {"艾滋病", "乙型肝炎"}
    assert all(i["dosage_full"] == "每日一次" for i in prod["indications"])


def test_manual_links_prefer_vendor_pdf(monkeypatch):
    import agent

    monkeypatch.setattr(agent, "_fetch_vendor_manual", lambda *a, **k: ("/manual/vendor1", {}, b""))
    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {
        "pdf_rel": "/manual/cde1", "detail_url": "https://cde.example/detail",
    })
    prod = {"generic_name": "测试药", "manufacturer": "测试厂家"}
    agent._fill_manual_links([prod])
    assert prod["manual_url"] == "/manual/vendor1"
    assert prod["manual_source"] == "vendor"


def test_manual_links_cde_fallback_when_no_vendor(monkeypatch):
    import agent

    monkeypatch.setattr(agent, "_fetch_vendor_manual", lambda *a, **k: ("", {}, b""))
    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {
        "pdf_rel": "/manual/cde1", "detail_url": "https://cde.example/detail",
    })
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: None)
    prod = {"generic_name": "测试药", "manufacturer": "测试厂家", "_skip_manual": True}
    agent._fill_manual_links([prod])
    assert prod["manual_url"] == "/manual/cde1"


def test_manual_links_ignore_39_manual(monkeypatch):
    import agent

    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {})
    monkeypatch.setattr(agent, "_fetch_vendor_manual", lambda *a, **k: ("", {}, b""))
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: None)
    prod = {
        "generic_name": "测试药", "manufacturer": "测试厂家",
        "_ypk_manual": {"url": "https://ypk.39.net/123/manual", "manufacturer": "测试厂家"},
    }
    agent._fill_manual_links([prod])
    assert prod.get("manual_url", "") == ""


def test_manual_links_dxy_fallback(monkeypatch):
    import agent

    monkeypatch.setattr(agent, "_fetch_vendor_manual", lambda *a, **k: ("", {}, b""))
    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {})
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: {
        "url": "https://drugs.dxy.cn/pc/drug/test",
    })
    prod = {"generic_name": "测试药", "manufacturer": "测试厂家"}
    agent._fill_manual_links([prod])
    assert prod["manual_url"] == "https://drugs.dxy.cn/pc/drug/test"
    assert prod["manual_source"] == "dxy"


def test_create_drug_merges_specs_for_same_indication(client):
    from db import SessionLocal
    from models import Drug

    generic = "PYTEST_SPEC_MERGE"
    base = {
        "generic_name": generic, "brand_name": "测试", "manufacturer": "测试厂家",
        "indication_short": "测试适应症", "indication_full": "测试适应症",
    }
    try:
        client.post("/drugs", json={**base, "specification": "5g/瓶"})
        client.post("/drugs", json={**base, "specification": "10g/瓶"})
        with SessionLocal() as s:
            rows = s.query(Drug).filter(Drug.generic_name == generic).all()
            assert len(rows) == 1
            assert "5g/瓶" in rows[0].specification and "10g/瓶" in rows[0].specification
    finally:
        with SessionLocal() as s:
            s.query(Drug).filter(Drug.generic_name == generic).delete()
            s.commit()


def test_source_indication_text_completeness():
    from indication_regex import is_complete_indication_text

    assert is_complete_indication_text("慢性成人乙型肝炎的治疗。")
    assert not is_complete_indication_text("炎症和")
    assert not is_complete_indication_text("不良事件（见")
    assert not is_complete_indication_text("或纤维化的组织学证据。")


def test_llm_short_validation_rejects_fragments():
    import indication_llm

    full = "与其他抗逆转录病毒药物联用，治疗成人HIV-1感染"
    assert not indication_llm._valid_short("与其他抗逆转录病", full, "HIV-1感染")
    assert not indication_llm._valid_short("纤维化", "或纤维化的组织学证据。", "纤维化")
    assert indication_llm._valid_short("HIV-1感染", full, "HIV-1感染")


def test_origin_registry_mapping_2020():
    import agent

    assert agent._judge_origin_by_reg("化药2类") == "改良型新药"
    assert agent._judge_origin_by_reg("化药2.1类") == "改良型新药"
    assert agent._judge_origin_by_reg("化药2.2类") == "改良型新药"
    assert agent._judge_origin_by_reg("化药2.3类") == "改良型新药"
    assert agent._judge_origin_by_reg("化药2.4类") == "改良型新药"
    assert agent._judge_origin_by_reg("生物制品2.2类") == "改良型新药"
    assert agent._judge_origin_by_reg("化药3类") == "仿制"
    assert agent._judge_origin_by_reg("化药4类") == "仿制"
    assert agent._judge_origin_by_reg("化药5.1类") == "原研"
    assert agent._judge_origin_by_reg("化药5.2类") == "仿制"
    assert agent._judge_origin_by_reg("化学药品3.1类") == ""
    assert agent._judge_origin_by_reg("生物制品3.3类") == "仿制"
    assert agent._judge_origin_by_reg("生物制品3.4类") == ""
    assert agent._judge_origin_by_reg("生物制品3类") == ""


def test_insurance_matching_uses_full_then_short():
    full = (
        "恩替卡韦适用于慢性成人乙型肝炎的治疗，有中度至重度炎症和/或纤维化的组织学证据。"
    )
    granule = main._match_nhi("恩替卡韦颗粒", "")
    assert main._insurance_result(granule, full, "乙型肝炎") == "2023年进入"
    solution = main._match_nhi("恩替卡韦口服溶液", "")
    assert main._insurance_result(solution, full, "乙型肝炎") == "2022年进入"


def test_nmpa_origin_preliminary_only_fills_blank(monkeypatch):
    import agent

    monkeypatch.setattr(agent.nmpa_source, "lookup", lambda name: {
        "found": True, "scope": "境外生产药品", "holder": "外企",
    })
    products = [
        {"manufacturer": "外企", "origin_type": ""},
        {"manufacturer": "国内厂", "origin_type": ""},
        {"manufacturer": "已有", "origin_type": "仿制"},
    ]
    agent._apply_nmpa_origin_preliminary(products, "某药")
    assert products[0]["origin_type"] == "原研"
    assert products[1]["origin_type"] == "仿制"
    assert products[2]["origin_type"] == "仿制"


def test_nmpa_origin_uses_earliest_domestic(monkeypatch):
    import agent

    monkeypatch.setattr(agent.nmpa_source, "lookup", lambda name: {
        "found": True, "scope": "境内生产药品", "holder": "境内厂",
        "reg_category": "化药1.1类",
    })
    products = [{"manufacturer": "境内厂", "origin_type": ""}]
    agent._apply_nmpa_origin_preliminary(products, "某药")
    assert products[0]["origin_type"] == "原研"


def test_nmpa_origin_excludes_modified_new_drug(monkeypatch):
    import agent

    monkeypatch.setattr(agent.nmpa_source, "lookup", lambda name: {
        "found": True, "scope": "境内生产药品", "holder": "湖南华纳大药厂",
        "reg_category": "化药2.2类",
    })
    assert agent._nmpa_origin_manufacturer("恩替卡韦颗粒") == ""


def test_add_nmpa_originator_when_pdf_has_only_other_forms(monkeypatch):
    import agent

    hit = {
        "found": True, "scope": "境内生产药品",
        "product_name": "恩替卡韦片", "brand_name": "博路定",
        "manufacturer": "中美上海施贵宝制药有限公司", "holder": "中美上海施贵宝制药有限公司",
        "dosage_form": "片剂", "specification": "0.5mg",
        "reg_category": "化药1.1类", "reg_no": "国药准字H20052237",
        "approved_date": "2005-11-14",
    }
    monkeypatch.setattr(agent, "_lookup_nmpa", lambda name: (hit, name))
    products = [{
        "generic_name": "恩替卡韦颗粒", "brand_name": "",
        "manufacturer": "湖南华纳大药厂股份有限公司", "origin_type": "改良型新药",
        "origin_region": "国产", "dosage_form": "颗粒剂",
        "indications": [], "nhsa_pdf_url": "http://x",
    }]
    agent._add_nmpa_originator(products, "恩替卡韦")
    assert len(products) == 2
    originator = products[1]
    assert originator["origin_type"] == "原研"
    assert originator["brand_name"] == "博路定"
    assert originator["manufacturer"] == "百时美施贵宝"
    assert originator["dosage_form"] == "片剂"
    assert originator["china_approval_date"] == "2005-11-14"
    # 再跑一次不能重复加
    agent._add_nmpa_originator(products, "恩替卡韦")
    assert len(products) == 2


def test_pdf_product_merges_into_existing_originator():
    import agent

    products = [{
        "generic_name": "美泊利珠单抗注射液", "brand_name": "新可来",
        "manufacturer": "葛兰素史克", "origin_type": "原研",
        "origin_region": "进口", "dosage_form": "注射剂",
        "indications": [], "nhsa_pdf_url": "", "nhsa_ppt_url": "",
    }]
    pdf_prod = {
        "generic_name": "美泊利珠单抗注射液", "brand_name": "新可来",
        "manufacturer": "葛兰素史克", "origin_type": "原研",
        "origin_region": "进口", "dosage_form": "注射剂",
        "indications": [{"indication_short": "哮喘", "indication_full": "哮喘"}],
        "nhsa_pdf_url": "http://x/a.pdf", "nhsa_ppt_url": "http://x/a.ppt",
    }
    assert agent._merge_pdf_into_originator(products, pdf_prod) is True
    assert len(products) == 1
    assert products[0]["indications"][0]["indication_short"] == "哮喘"
    assert products[0]["nhsa_pdf_url"] == "http://x/a.pdf"


def test_pdf_other_form_is_not_merged_into_originator():
    import agent

    products = [{
        "generic_name": "恩替卡韦片", "brand_name": "博路定",
        "manufacturer": "百时美施贵宝", "origin_type": "原研",
        "origin_region": "国产", "dosage_form": "片剂",
        "indications": [], "nhsa_pdf_url": "", "nhsa_ppt_url": "",
    }]
    granule = {
        "generic_name": "恩替卡韦颗粒", "brand_name": "",
        "manufacturer": "湖南华纳大药厂", "origin_type": "改良型新药",
        "origin_region": "国产", "dosage_form": "颗粒剂",
        "indications": [], "nhsa_pdf_url": "http://x/granule.pdf",
    }
    assert agent._merge_pdf_into_originator(products, granule) is False


def test_flatten_rejects_english_usage_and_contaminated_fields():
    data = {
        "generic_name": "PYTEST_CLEAN_FIELDS",
        "products": [{
            "generic_name": "PYTEST_CLEAN_FIELDS",
            "brand_name": "PYTEST_CLEAN_FIELDS片",
            "specification": "300mg用法用量成人和儿童推荐剂量",
            "indications": [{
                "indication_short": "测试适应症",
                "indication_full": "测试适应症",
                "dosage_full": "The usual dose is one tablet once daily.",
            }],
        }],
    }
    rows = main.flatten_to_rows(data)
    assert rows
    assert rows[0]["brand_name"] == ""
    assert rows[0]["specification"] == "300mg"
    assert rows[0]["dosage"] == ""
    assert "英文用法用量已留空" in rows[0]["data_note"]


def test_flatten_rejects_spec_from_other_combination():
    data = {
        "generic_name": "PYTEST_SPEC_DRUG",
        "products": [{
            "generic_name": "PYTEST_SPEC_DRUG",
            "specification": "每片含拉米夫定300mg和多替拉韦钠50mg",
            "indications": [{"indication_short": "测试适应症", "indication_full": "测试适应症"}],
        }],
    }
    rows = main.flatten_to_rows(data)
    assert rows
    assert rows[0]["specification"] == ""
    assert "规格与其他成分不一致" in rows[0]["data_note"]


def test_manual_route_redirects_to_login_with_next():
    from fastapi.testclient import TestClient

    c = TestClient(main.app, follow_redirects=False)
    res = c.get("/manual/8e6ca74c56937eaed1375f78c22c34d5")
    assert res.status_code == 302
    assert res.headers["location"].startswith("/login?next=")


def test_normalize_manufacturer_maps_gsk_english_entities():
    from agent import normalize_manufacturer

    assert normalize_manufacturer("Glaxo Operations UK Limited") == "葛兰素史克"
    assert normalize_manufacturer("GlaxoSmithKline Trading Services Limited") == "葛兰素史克"
    # 益平维的波兰受托生产厂（原 GSK 波兹南工厂）
    assert normalize_manufacturer("Delpharm Poznan S.A") == "葛兰素史克"
    assert normalize_manufacturer("Delpharm Poznań Spółka Akcyjna") == "葛兰素史克"
    assert normalize_manufacturer("Delpharm Milano S.r.l.") != "葛兰素史克"


def test_insurance_result_stroke_alias_and_prostate_regimen():
    stroke = main.NHI_DICT["注射用尤瑞克林|注射剂"]
    assert main._insurance_result(
        stroke, "轻-中度急性血栓性脑梗死", "脑梗死"
    ) == "2020年进入"

    olaparib = main.NHI_DICT["奥拉帕利片|口服常释剂型"]
    combo = (
        "前列腺癌•奥拉帕利联合阿比特龙和泼尼松或泼尼松龙用于携带胚系或体细胞BRCA突变"
        "（gBRCAm或sBRCAm）的转移性去势抵抗性前列腺癌（mCRPC）成人患者的治疗"
    )
    mono = (
        "前列腺癌•奥拉帕利单药用于携带胚系或体细胞BRCA突变（gBRCAm或sBRCAm）且"
        "既往治疗（包括一种新型内分泌药物）失败的转移性去势抵抗性前列腺癌成人患者的治疗"
    )
    assert main._insurance_result(olaparib, combo, "前列腺癌") == "未纳入"
    assert main._insurance_result(olaparib, mono, "前列腺癌") == "2023年进入，2027年退出"


def test_clamp_indication_insurance_text_uses_first_year_after_listing():
    tenofovir = main.NHI_DICT["替诺福韦二吡呋酯|口服常释剂型"]
    assert main._clamp_indication_insurance_text(
        "2017年进入", "2024-01", tenofovir
    ) == "2024年进入"


def test_single_indication_uses_china_listing_date():
    data = {
        "generic_name": "丙酚替诺福韦",
        "drug_type": "化学药",
        "products": [{
            "generic_name": "丙酚替诺福韦",
            "brand_name": "韦立得",
            "manufacturer": "吉利德",
            "origin_type": "原研",
            "origin_region": "进口",
            "dosage_form": "片剂",
            "china_approval_date": "2018-11-08",
            "indications": [{
                "indication_short": "慢性乙型肝炎",
                "indication_full": "慢性乙型肝炎",
                "approval_country": "中国",
                "approval_date": "",
            }],
            "nhsa_pdf_url": "",
            "nhsa_ppt_url": "",
        }],
    }
    rows = main.flatten_to_rows(data)
    assert rows[0]["indication_approval_date"] == "2018-11-08"
    assert rows[0]["insurance_status_text"] == "2020年进入（基本医保）"


def test_dxy_search_item_parses_brand_manufacturer_spec():
    import dxy_source

    parsed = dxy_source._parse_search_item({
        "href": "/pc/drug/test",
        "text": (
            "丁苯酞氯化钠注射液（恩必普） 100ml：丁苯酞25mg与氯化钠0.9g\n\n"
            "厂商：石药集团恩必普药业有限公司   成分：本品活性成份为丁苯酞"
        ),
    })
    assert parsed["generic_name"] == "丁苯酞氯化钠注射液"
    assert parsed["brand_name"] == "恩必普"
    assert parsed["manufacturer"] == "石药集团恩必普药业有限公司"
    assert parsed["specification"] == "100ml：丁苯酞25mg与氯化钠0.9g"


def test_mepolizumab_unrestricted_years_only_cover_earlier_approvals():
    nhi = main.NHI_DICT["美泊利珠单抗注射液|注射剂"]
    cases = [
        ("1.用于未充分控制的以血嗜酸性粒细胞升高为特征的慢性阻塞性肺疾病（COPD）成人患者的维持治疗；",
         "慢性阻塞性肺疾病", "2025-12-16", "2027年进入"),
        ("2.作为鼻内皮质类固醇的附加维持治疗药物，用于治疗全身性皮质类固醇和/或手术治疗无法充分控制疾病的慢性鼻窦炎伴鼻息肉（CRSwNP）成人患者；",
         "慢性鼻窦炎伴鼻息肉", "2025-01-02", "2026年进入"),
        ("3.用于成人和12岁及以上青少年重度嗜酸粒细胞性哮喘(SEA)的维持治疗；",
         "哮喘", "2023-12-26", "2024年进入"),
        ("4.用于成人嗜酸性肉芽肿性多血管炎（EGPA）。",
         "嗜酸性肉芽肿性多血管炎", "2021-11", "2023年进入"),
    ]
    for full, short, appr, expected in cases:
        assert main._insurance_result(nhi, full, short, appr) == expected


def test_flatten_rule_validation_does_not_write_note():
    data = {
        "generic_name": "美泊利珠单抗注射液",
        "products": [{
            "generic_name": "美泊利珠单抗注射液",
            "brand_name": "新可来",
            "manufacturer": "葛兰素史克",
            "origin_type": "原研",
            "dosage_form": "注射剂",
            "china_approval_date": "2021-11",
            "indications": [{
                "indication_short": "高嗜酸性粒细胞增多综合征",
                "indication_full": "用于成人和12岁及以上青少年无明确的非血液学继发性病因的高嗜酸性粒细胞增多综合征（HES）的治疗",
                "approval_country": "中国",
                "approval_date": "2026-06",
            }],
            "nhsa_pdf_url": "",
            "nhsa_ppt_url": "",
        }],
    }
    rows = main.flatten_to_rows(data)
    assert rows
    assert rows[0]["insurance_status_text"] == "未纳入"
    assert "不早于进医保" not in rows[0]["data_note"]


def test_overseas_indication_skips_china_covered_disease():
    import agent

    short = "慢阻肺病（COPD）控制不佳且有嗜酸性粒细胞表型的成年患者的附加维持治疗"
    prod = {
        "generic_name": "美泊利珠单抗注射液",
        "brand_name": "新可来",
        "indications": [{
            "indication_short": "慢性阻塞性肺疾病",
            "indication_full": "用于未充分控制的以血嗜酸性粒细胞升高为特征的慢性阻塞性肺疾病（COPD）成人患者的维持治疗",
            "approval_country": "中国",
        }],
    }
    web_ov = agent.WebPatchResult(overseas_indications=[{
        "brand_name": "新可来", "country": "美国",
        "indication_short": short, "approval_date": "",
    }])
    agent._apply_overseas_indications(
        prod, web_ov, [{"title": "x", "content": short}],
        {"慢性阻塞性肺疾病"}, "新可来",
    )
    assert len(prod["indications"]) == 1


def test_nmpa_origin_helpers_exclude_api_and_match_origin_manufacturer():
    import nmpa_source

    assert nmpa_source._origin_manufacturer("上海葛兰素史克药业有限公司") == "葛兰素史克"
    assert nmpa_source._origin_manufacturer("中美上海施贵宝制药有限公司") == "百时美施贵宝"
    assert nmpa_source._detail_is_api("富马酸替诺福韦二吡呋酯", {"剂型": "原料药"})
    assert nmpa_source._detail_is_api("恩替卡韦", {})
    assert not nmpa_source._detail_is_api("恩替卡韦片", {"剂型": "片剂"})


def test_nmpa_400_blank_page_blocks_and_fails_fast(monkeypatch):
    import json

    import nmpa_source

    monkeypatch.setattr(nmpa_source, "_nmpa_blocked_until", 0.0)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_strikes", 0)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_reason", "")
    monkeypatch.setattr(nmpa_source.time, "sleep", lambda _seconds: None)

    class Browser:
        def __init__(self):
            self.calls = 0

        def call(self, *args, **kwargs):
            self.calls += 1

        def js(self, expression):
            if "placeholder" in expression:
                return False
            if "responseStatus" in expression:
                return json.dumps({"status": 400, "html_len": 39})
            return None

    browser = Browser()
    with pytest.raises(nmpa_source.NmpaError, match="HTTP 400"):
        nmpa_source._open_and_search(browser, "恩替卡韦", "境内生产药品")
    assert nmpa_source._nmpa_block_strikes == 1

    with pytest.raises(nmpa_source.NmpaError, match="暂不可用"):
        nmpa_source._open_and_search(browser, "恩替卡韦", "境内生产药品")
    assert browser.calls == 1


def test_nmpa_detail_400_blank_page_blocks_and_fails_fast(monkeypatch):
    import json

    import nmpa_source

    monkeypatch.setattr(nmpa_source, "_nmpa_blocked_until", 0.0)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_strikes", 0)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_reason", "")
    monkeypatch.setattr(nmpa_source.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(nmpa_source, "_goto_row_page", lambda *args, **kwargs: True)

    class Browser:
        def js(self, expression):
            if "btn.click()" in expression:
                return "ok"
            if "location.href" in expression:
                return "https://datasearch.nmpa.gov.cn/datasearch/search-info.html?nmpa=x"
            if "responseStatus" in expression:
                return json.dumps({"status": 400, "html_len": 39})
            return None

    with pytest.raises(nmpa_source.NmpaError, match="详情页"):
        nmpa_source._read_detail(Browser(), "国药准字H20203197")
    assert nmpa_source._nmpa_block_strikes == 1


def test_nmpa_detail_verification_page_stops_without_reopen(monkeypatch, caplog):
    """详情表格值为空且页面要求滑块验证：直接熔断，不能重开检索页再刷详情。"""
    import json

    import nmpa_source

    monkeypatch.setattr(nmpa_source, "_nmpa_blocked_until", 0.0)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_strikes", 0)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_reason", "")
    monkeypatch.setattr(nmpa_source.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(nmpa_source, "_goto_row_page", lambda *args, **kwargs: True)
    monkeypatch.setattr(nmpa_source, "_open_and_search", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("验证页不应再重新搜索/打开详情")))

    class Browser:
        def __init__(self):
            self.rows = [["批准文号", "国药准字H20080032"], ["商品名", ""], ["生产单位", ""]]
            self.window_shown = False

        def show_window(self):
            self.window_shown = True
            return True

        def js(self, expression):
            if "btn.click()" in expression:
                return "ok"
            if "location.href" in expression:
                return "https://datasearch.nmpa.gov.cn/datasearch/search-info.html?nmpa=x"
            if "responseStatus" in expression:
                return json.dumps({"status": 200, "html_len": 161336})
            if "document.body.innerText" in expression:
                return "境内生产药品 ——基本信息\n请完成安全验证\n向右滑动完成验证"
            if "td.innerText" in expression:
                return json.dumps(self.rows, ensure_ascii=False)
            return None

    browser = Browser()
    with caplog.at_level("WARNING"):
        with pytest.raises(nmpa_source.NmpaError, match="安全验证"):
            nmpa_source._read_detail(browser, "国药准字H20080032")
    assert browser.window_shown is True
    assert nmpa_source._nmpa_block_strikes == 1
    assert "已显示浏览器窗口" in caplog.text


def test_nmpa_manual_verification_cleared_on_new_query(monkeypatch):
    """新一轮查询解除人工验证拦截，但不清除普通限流冷却。"""
    import time

    import nmpa_source

    future = time.monotonic() + 200
    monkeypatch.setattr(nmpa_source, "_nmpa_blocked_until", future)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_strikes", 1)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_reason", nmpa_source._MANUAL_VERIFY_REASON)
    with pytest.raises(nmpa_source.NmpaError, match="等待人工完成安全验证"):
        nmpa_source._ensure_nmpa_available()
    nmpa_source.clear_manual_verification()
    assert nmpa_source._nmpa_blocked_until == 0.0
    assert nmpa_source._nmpa_block_strikes == 0
    assert nmpa_source._nmpa_block_reason == ""

    monkeypatch.setattr(nmpa_source, "_nmpa_blocked_until", future)
    monkeypatch.setattr(nmpa_source, "_nmpa_block_reason", "HTTP 429")
    nmpa_source.clear_manual_verification()
    assert nmpa_source._nmpa_block_reason == "HTTP 429"


def test_browser_show_window_moves_and_brings_front():
    from cde_source import _Browser

    browser = _Browser.__new__(_Browser)
    calls = []

    def fake_call(method, **params):
        calls.append((method, params))
        if method == "Browser.getWindowForTarget":
            return {"result": {"windowId": 7}}
        return {"result": {}}

    browser.call = fake_call
    assert browser.show_window() is True
    assert [method for method, _ in calls] == [
        "Browser.getWindowForTarget", "Browser.setWindowBounds", "Page.bringToFront",
    ]
    assert calls[1][1]["windowId"] == 7
    assert calls[1][1]["bounds"]["windowState"] == "normal"
    assert calls[1][1]["bounds"]["left"] == 80


def test_nmpa_detail_empty_stops_without_reopening(monkeypatch, caplog):
    """没有验证提示但 15 秒轮询后仍为空：停止并缓存，不再整页重开重试。"""
    import nmpa_source

    monkeypatch.setattr(nmpa_source, "_read_detail", lambda browser, reg_no: {})
    monkeypatch.setattr(nmpa_source, "_on_detail_page", lambda browser: False)
    monkeypatch.setattr(nmpa_source, "_open_and_search", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("不应重新搜索并再次打开详情")))
    cache = {}
    with caplog.at_level("WARNING"):
        assert nmpa_source._read_candidate_detail(object(), "某药片", "境内生产药品",
                                                  "国药准字H20080032", cache) == {}
    assert cache["国药准字H20080032"] == {}
    assert "不重开页面" in caplog.text


def test_nmpa_origin_uses_production_unit():
    import agent

    products = []
    agent._add_nmpa_originator(products, "富马酸替诺福韦二吡呋酯片", {
        "found": True, "scope": "境内生产药品", "reg_category": "",
        "holder": "上海葛兰素史克药业有限公司",
        "manufacturer": "上海迪赛诺医药集团股份有限公司",
        "dosage_form": "片剂", "product_name": "富马酸替诺福韦二吡呋酯片",
        "brand_name": "", "reg_no": "国药准字H20153090",
        "approved_date": "2024-10-16", "specification": "300mg",
    })
    assert products[0]["manufacturer"] == "上海迪赛诺医药"


def test_nmpa_same_product_name_accepts_interferon_subtypes():
    import nmpa_source

    assert nmpa_source._same_product_name("聚乙二醇干扰素α-2a注射液", "聚乙二醇干扰素α")
    assert nmpa_source._same_product_name("聚乙二醇干扰素α-2b注射液", "聚乙二醇干扰素α")
    assert nmpa_source._same_product_name("聚乙二醇干扰素α-2b注射液", "聚乙二醇干扰素")
    assert not nmpa_source._same_product_name(
        "聚乙二醇干扰素α-2a注射液", "聚乙二醇干扰素α-2b"
    )


def test_nmpa_generics_skip_origin_regno_and_use_product_name(monkeypatch):
    import agent

    products = [{
        "generic_name": "艾米替诺福韦片", "brand_name": "恒沐",
        "manufacturer": "江苏豪森", "origin_type": "原研",
        "_nmpa_reg_no": "国药准字H20210029", "indications": [],
    }]
    rows = [
        {"manufacturer": "常州恒邦药业有限公司,江苏豪森药业集团有限公司",
         "brand_name": "恒沐", "reg_no": "国药准字H20210029",
         "product_name": "艾米替诺福韦片", "year": 2021,
         "dosage_form": "片剂", "specification": "25mg", "reg_category": ""},
        {"manufacturer": "齐鲁制药有限公司", "brand_name": "",
         "reg_no": "国药准字H20210030", "product_name": "艾米替诺福韦片",
         "year": 2021, "dosage_form": "片剂", "specification": "25mg",
         "reg_category": ""},
    ]
    monkeypatch.setattr(
        agent.nmpa_source, "list_domestic",
        lambda *args, **kwargs: {"total": 2, "rows": rows, "search_total": 2},
    )
    info = agent._add_generics_from_nmpa(
        products, "艾米替诺福韦", set(), copy_indications=False
    )
    assert info["added"] == 1
    assert products[1]["manufacturer"] == "齐鲁"
    assert products[1]["generic_name"] == "艾米替诺福韦片"


def test_dxy_brand_fill_requires_manufacturer_match():
    import agent

    prod = {
        "generic_name": "富马酸替诺福韦二吡呋酯片",
        "brand_name": "", "manufacturer": "葛兰素史克",
    }
    agent._fill_brand_from_dxy_hit(prod, {
        "brand_name": "倍信", "manufacturer": "上海迪赛诺医药",
    })
    assert prod["brand_name"] == ""
    agent._fill_brand_from_dxy_hit(prod, {
        "brand_name": "韦瑞德", "manufacturer": "葛兰素史克",
    })
    assert prod["brand_name"] == "韦瑞德"


def test_normalize_indications_dedupes_and_fills_origin_child_hbv():
    import agent

    adult_full = (
        "恩替卡韦适用于病毒复制活跃，血清丙氨酸氨基转移酶(ALT)持续升高或肝脏组织学"
        "显示有活动性病变的慢性成人乙型肝炎的治疗（包括代偿及失代偿期肝病患者）。"
    )
    child_full = (
        "也适用于治疗2岁至<18岁慢性HBV感染代偿性肝病的核苷初治儿童患者，"
        "有病毒复制活跃和血清ALT水平持续升高的证据。"
    )
    adult = {"indication_short": "乙型肝炎", "indication_full": adult_full}
    child = {"indication_short": "HBV感染", "indication_full": child_full}
    combined = {
        "indication_short": "乙型肝炎",
        "indication_full": adult_full + child_full,
    }
    origin = {
        "generic_name": "恩替卡韦片", "manufacturer": "百时美施贵宝",
        "origin_type": "原研", "indications": [adult],
    }
    generic = {
        "generic_name": "恩替卡韦片", "manufacturer": "北京百奥",
        "origin_type": "仿制", "indications": [combined, adult, child],
    }
    agent._normalize_indication_outputs([origin, generic])
    assert len(generic["indications"]) == 2
    assert len(origin["indications"]) == 2
    assert any(x["indication_short"] == "HBV感染" for x in origin["indications"])


def test_brand_helpers_reject_manufacturer_like_and_extract_parentheses():
    import agent

    assert agent._brand_is_manufacturer_like("上海吉利德", "吉利德")
    assert not agent._brand_is_manufacturer_like("韦立得", "吉利德")
    assert agent._brand_from_drug_title(
        "富马酸丙酚替诺福韦片（韦立得）", "富马酸丙酚替诺福韦片"
    ) == "韦立得"
    assert agent._brand_from_drug_title("恩替卡韦分散片(润众)") == "润众"


def test_dxy_search_strict_requires_brand_or_manufacturer(monkeypatch):
    import dxy_source

    monkeypatch.setattr(dxy_source, "search_candidates", lambda name, manufacturer="": [
        {"brand_name": "某原研", "manufacturer": "外企", "title": "外企药", "url": "u1"},
        {"brand_name": "目标品牌", "manufacturer": "目标厂", "title": "目标品牌药", "url": "u2"},
    ])
    assert dxy_source.search("x", "目标厂", brand="", strict=True)["url"] == "u2"
    assert dxy_source.search("x", "其他厂", brand="", strict=True) is None
    assert dxy_source.search("x", "其他厂", brand="目标品牌", strict=True)["url"] == "u2"


def test_manual_links_generic_falls_back_to_origin_with_note(monkeypatch):
    import agent

    monkeypatch.setattr(agent, "_fetch_vendor_manual", lambda *a, **k: ("", {}, b""))
    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {})
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: None)
    origin = {
        "generic_name": "某药片", "brand_name": "原研名", "manufacturer": "原研厂",
        "origin_type": "原研", "manual_url": "/manual/origin", "data_note": "",
    }
    generic = {
        "generic_name": "某药片", "brand_name": "仿制名", "manufacturer": "仿制厂",
        "origin_type": "仿制", "manual_url": "", "data_note": "与原研药一致",
    }
    agent._fill_manual_links([origin, generic])
    assert generic["manual_url"] == "/manual/origin"
    assert generic["manual_source"] == "origin_ref"
    assert "参考原研" in generic["data_note"]
    assert "与原研药一致" in generic["data_note"]


def test_generic_rows_fill_three_even_when_origin_manufacturer_in_nmpa_list(monkeypatch):
    import agent

    rows = [
        {"manufacturer": "原研厂", "brand_name": "原研名", "year": 2005,
         "reg_no": "H20050001", "dosage_form": "片剂", "specification": "1mg"},
        {"manufacturer": "仿制1", "brand_name": "", "year": 2010,
         "reg_no": "H20100001", "dosage_form": "片剂", "specification": "1mg"},
        {"manufacturer": "仿制2", "brand_name": "", "year": 2011,
         "reg_no": "H20110001", "dosage_form": "片剂", "specification": "1mg"},
        {"manufacturer": "仿制3", "brand_name": "", "year": 2012,
         "reg_no": "H20120001", "dosage_form": "片剂", "specification": "1mg"},
    ]
    calls = {}

    def fake_list_domestic(name, max_details=5, **kwargs):
        calls["max_details"] = max_details
        return {"total": 4, "rows": rows[:max_details]}

    monkeypatch.setattr(agent.nmpa_source, "list_domestic", fake_list_domestic)
    products = [{
        "generic_name": "某药片", "brand_name": "原研名", "manufacturer": "原研厂",
        "origin_type": "原研", "dosage_form": "片剂",
        "indications": [{"indication_short": "测试", "indication_full": "测试",
                         "approval_country": "中国", "approval_date": ""}],
    }]
    info = agent._add_generics_from_nmpa(products, "某药片", set())
    assert info["added"] == 3
    assert calls["max_details"] > 3
    assert [p["manufacturer"] for p in products[1:]] == ["仿制1", "仿制2", "仿制3"]


def test_enrich_official_does_not_overwrite_web_brand_with_other_company(monkeypatch):
    import agent

    monkeypatch.setattr(agent.nmpa_source, "lookup", lambda name: {
        "found": True, "scope": "境内生产药品",
        "product_name": "富马酸替诺福韦二吡呋酯片",
        "brand_name": "", "holder": "上海葛兰素史克药业有限公司",
        "manufacturer": "上海迪赛诺医药集团股份有限公司",
        "dosage_form": "片剂", "specification": "300mg",
    })
    monkeypatch.setattr(agent.catalog_source, "lookup", lambda *a, **k: {})
    prod = {
        "generic_name": "富马酸替诺福韦二吡呋酯", "brand_name": "立生诺",
        "manufacturer": "北京双鹭", "origin_type": "仿制", "indications": [],
    }
    agent._enrich_official([prod])
    assert prod["manufacturer"] == "北京双鹭"
    assert prod["brand_name"] == "立生诺"


def test_nmpa_pick_origin_prefers_origin_manufacturer_and_skips_api(monkeypatch):
    import nmpa_source

    rows = [
        {"product_name": "富马酸替诺福韦二吡呋酯", "reg_no": "国药准字H20130087",
         "manufacturer": "安徽贝克制药股份有限公司"},
        {"product_name": "富马酸替诺福韦二吡呋酯片", "reg_no": "国药准字H20103618",
         "manufacturer": "安徽贝克生物制药有限公司"},
        {"product_name": "富马酸替诺福韦二吡呋酯片", "reg_no": "国药准字H20133057",
         "manufacturer": "中孚药业股份有限公司"},
        {"product_name": "富马酸替诺福韦二吡呋酯片", "reg_no": "国药准字H20153090",
         "manufacturer": "上海迪赛诺医药集团股份有限公司"},
    ]
    details = {
        "国药准字H20130087": {"剂型": "原料药", "生产单位": "安徽贝克制药股份有限公司"},
        "国药准字H20103618": {"剂型": "片剂", "生产单位": "安徽贝克生物制药有限公司",
                             "上市许可持有人": "安徽贝克生物制药有限公司"},
        "国药准字H20133057": {"剂型": "片剂", "生产单位": "中孚药业股份有限公司",
                             "上市许可持有人": "中孚药业股份有限公司"},
        "国药准字H20153090": {"剂型": "片剂", "商品名": "韦瑞德",
                             "生产单位": "上海迪赛诺医药集团股份有限公司",
                             "上市许可持有人": "上海葛兰素史克药业有限公司"},
    }
    monkeypatch.setattr(
        nmpa_source, "_read_candidate_detail",
        lambda browser, drug_name, scope, reg_no, cache: details.get(reg_no, {}),
    )
    picked = nmpa_source._pick_origin_candidate(
        object(), "富马酸替诺福韦二吡呋酯", "境内生产药品", rows, len(rows), {}
    )
    assert picked is not None
    candidate, selected_row = picked
    assert candidate["product_name"] == "富马酸替诺福韦二吡呋酯片"
    assert candidate["reg_no"] == "国药准字H20153090"
    assert candidate["brand_name"] == "韦瑞德"
    assert candidate["dosage_form"] == "片剂"
    assert selected_row["reg_no"] == "国药准字H20153090"


def test_supplement_39_brand_from_title_only_for_origin(monkeypatch):
    import agent

    monkeypatch.setattr(agent.cde_source, "fetch_manual_link", lambda *a, **k: {})
    monkeypatch.setattr(agent.dxy_source, "search", lambda *a, **k: None)
    monkeypatch.setattr(agent.baike_source, "fetch_drug", lambda *a, **k: {})
    monkeypatch.setattr(agent.ypk39_source, "fetch", lambda *a, **k: {
        "title": "富马酸丙酚替诺福韦片(韦立得)", "manufacturer": "",
        "indications": "", "usage": "",
    })
    origin = {
        "generic_name": "富马酸丙酚替诺福韦片", "brand_name": "", "manufacturer": "吉利德",
        "origin_type": "原研", "indications": [], "manual_url": "",
    }
    generic = {
        "generic_name": "富马酸丙酚替诺福韦片", "brand_name": "", "manufacturer": "齐鲁",
        "origin_type": "仿制", "indications": [], "manual_url": "",
    }
    agent._supplement_public_sources([origin, generic])
    assert origin["brand_name"] == "韦立得"
    assert generic["brand_name"] == ""


def test_fill_from_dxy_list_rejects_manufacturer_as_brand(monkeypatch):
    import agent

    monkeypatch.setattr(agent.dxy_source, "search_candidates", lambda *a, **k: [{
        "generic_name": "富马酸丙酚替诺福韦片", "brand_name": "上海吉利德",
        "manufacturer": "吉利德", "specification": "25mg", "title": "富马酸丙酚替诺福韦片（上海吉利德）",
        "url": "u",
    }])
    prod = {
        "generic_name": "富马酸丙酚替诺福韦片", "brand_name": "", "manufacturer": "吉利德",
        "origin_type": "原研", "specification": "",
    }
    agent._fill_from_dxy_list([prod])
    assert prod["brand_name"] == ""


def test_ppt_brand_stops_before_manufacturer_line():
    from skill_vision_parser import _extract_brand_from_text

    text = "通用名：拉米夫定多替拉韦片\n商品名：多伟托\n葛兰素史克（中国）投资有限公司\n目录"
    assert _extract_brand_from_text(text) == "多伟托"
    assert _extract_brand_from_text("商品名：多伟托 葛兰素史克（中国）投资有限公司") == "多伟托"


def test_numbered_split_keeps_hiv_subclauses_in_one_indication():
    import re

    from indication_regex import _short, _split_numbered, is_complete_indication_text

    block = (
        "作为完整治疗方案用于以下两类对本品任一成分无已知耐药相关突变的1型人类免疫缺陷病毒"
        "（HIV-1）感染成人及12岁以上青少年（体重至少40公斤）患者：（1）无抗逆转录病毒治疗史"
        "的患者；（2）作为替代治疗方案，用于接受稳定抗逆转录治疗达到病毒学抑制"
        "（HIV-1 RNA＜50拷贝/mL）且无治疗失败史的患者。"
    )
    parts = _split_numbered(block)
    assert parts == [re.sub(r"\s+", "", block)]
    assert _short(parts[0]) == "HIV感染"
    assert is_complete_indication_text("1）感染成人及12岁以上青少年（体重至少40公斤）患者：（1）无抗逆转录病毒治疗史的患者；（") is False


def test_hiv_infection_not_labeled_as_aids_and_keeps_insurance_status():
    from disease_terms import ALIASES_DICT, DISEASE_ALIASES
    from indication_llm import _fix_hiv_label
    import main

    assert ALIASES_DICT["hiv"] == "HIV感染"
    assert "HIV" not in DISEASE_ALIASES["艾滋病"]
    assert "艾滋病病毒感染" in DISEASE_ALIASES["HIV感染"]
    assert _fix_hiv_label("艾滋病", "人类免疫缺陷病毒(HIV)感染的成人") == "HIV感染"
    assert _fix_hiv_label("艾滋病", "艾滋病") == "艾滋病"

    full = (
        "作为完整治疗方案用于以下两类对本品任一成分无已知耐药相关突变的1型人类免疫缺陷病毒"
        "（HIV-1）感染成人及12岁以上青少年（体重至少40公斤）患者：（1）无抗逆转录病毒治疗史"
        "的患者；（2）作为替代治疗方案，用于接受稳定抗逆转录治疗达到病毒学抑制"
        "（HIV-1 RNA＜50拷贝/mL）且无治疗失败史的患者。"
    )
    nhi = main.NHI_DICT["拉米夫定多替拉韦片|口服常释剂型"]
    assert main._insurance_result(nhi, full, "HIV感染") == "2022年进入"


def test_dedupe_indications_merges_synonym_short_and_keeps_date():
    import agent

    full_prefix = (
        "季节性过敏性鼻炎本品用于鼻用糖皮质激素联合抗组胺药物治疗后症状控制不佳的"
        "成人中重度季节性过敏性鼻炎患者。"
    )
    full_plain = (
        "本品用于鼻用糖皮质激素联合抗组胺药物治疗后症状控制不佳的"
        "成人中重度季节性过敏性鼻炎患者。"
    )
    prod = {
        "generic_name": "测试药",
        "indications": [
            {
                "indication_short": "鼻炎",
                "indication_subtype": "季节性过敏性鼻炎",
                "indication_full": full_prefix,
                "approval_country": "中国",
            },
            {
                "indication_short": "过敏性鼻炎",
                "indication_subtype": "季节性过敏性鼻炎",
                "indication_full": full_plain,
                "approval_country": "中国",
                "approval_date": "2025-02-07",
            },
        ],
    }
    agent._dedupe_product_indications(prod)
    assert len(prod["indications"]) == 1
    kept = prod["indications"][0]
    assert kept["indication_short"] == "过敏性鼻炎"
    assert kept["approval_date"] == "2025-02-07"
    assert agent._normalize_disease_with_dict("结节性瘙痒") == "结节性痒疹"
    assert agent._normalize_disease_with_dict("鼻息肉") == "慢性鼻窦炎伴鼻息肉"


def test_merge_duplicate_products_merges_same_brand_different_manufacturer():
    import agent

    generic = {
        "generic_name": "某单抗注射液", "brand_name": "某商品名",
        "manufacturer": "成都生产厂", "origin_type": "仿制",
        "data_note": "参考原研", "_nmpa_reg_no": "S20240040",
        "indications": [{"indication_short": "鼻炎", "indication_full": "鼻炎"}],
    }
    origin = {
        "generic_name": "某单抗注射液", "brand_name": "某商品名",
        "manufacturer": "原研持有人", "origin_type": "原研",
        "indications": [{"indication_short": "结节性痒疹", "indication_full": "结节性痒疹"}],
    }
    products = [generic, origin]
    agent._merge_duplicate_products(products)
    assert len(products) == 1
    assert products[0]["origin_type"] == "原研"
    assert products[0]["manufacturer"] == "原研持有人"
    assert products[0]["_nmpa_reg_no"] == "S20240040"
    assert {x["indication_short"] for x in products[0]["indications"]} == {"鼻炎", "结节性痒疹"}


def test_add_generics_skips_existing_brand(monkeypatch):
    import agent

    rows = [{
        "manufacturer": "生产厂B", "brand_name": "某商品名", "reg_no": "H20240002",
        "product_name": "某药片", "year": 2024, "dosage_form": "片剂",
        "specification": "1mg", "reg_category": "3类",
    }]
    monkeypatch.setattr(
        agent.nmpa_source, "list_domestic",
        lambda *args, **kwargs: {"total": 1, "rows": rows},
    )
    products = [{
        "generic_name": "某药片", "brand_name": "某商品名",
        "manufacturer": "原研厂", "origin_type": "原研", "indications": [],
    }]
    info = agent._add_generics_from_nmpa(products, "某药片", set())
    assert info["added"] == 0
    assert len(products) == 1


def test_approval_date_official_single_source_and_month_day():
    from approval_dates import resolve_from_hits

    hits = [{
        "title": "某单抗获批新适应症",
        "content": "12月25日，NMPA官网显示，某单抗获批新适应症，用于治疗结节性瘙痒。",
        "url": "https://www.keymedbio.com/cn/newsd.html?id=8&type=2#1",
        "date": "2026-12-28",
    }]
    got = resolve_from_hits(hits, "结节性瘙痒", "用于治疗成人中重度结节性瘙痒", "2024-09")
    assert got and got["date"] == "2026-12-25"


def test_indication_llm_keeps_age_qualified_subtype():
    from indication_llm import subset_valid

    full = "本品用于治疗青少年中重度特应性皮炎患者。"
    assert subset_valid("青少年特应性皮炎", "特应性皮炎", full)
    assert subset_valid("青少年中重度特应性皮炎", "特应性皮炎", full)
    assert not subset_valid("中重度特应性皮炎", "特应性皮炎", full)


def test_fill_missing_approval_dates_not_limited_to_two(monkeypatch):
    import agent

    calls = []

    def fake_resolve(search_fn, generic, full, short, china_date):
        calls.append(short)
        return {"date": f"2026-01-{len(calls):02d}", "source": "https://www.keymedbio.com/news"}

    monkeypatch.setattr(agent, "resolve_indication_approval_date", fake_resolve)
    prod = {
        "generic_name": "某单抗注射液", "brand_name": "某商品名",
        "manufacturer": "原研厂", "origin_type": "原研",
        "china_approval_date": "2024-09",
        "indications": [
            {"indication_short": "鼻炎", "indication_subtype": "季节性过敏性鼻炎",
             "indication_full": "用于成人季节性过敏性鼻炎", "approval_country": "中国"},
            {"indication_short": "鼻窦炎", "indication_subtype": "慢性鼻窦炎伴鼻息肉",
             "indication_full": "用于成人慢性鼻窦炎伴鼻息肉", "approval_country": "中国"},
            {"indication_short": "特应性皮炎", "indication_subtype": "成人特应性皮炎",
             "indication_full": "用于成人中重度特应性皮炎", "approval_country": "中国"},
            {"indication_short": "特应性皮炎", "indication_subtype": "青少年特应性皮炎",
             "indication_full": "用于青少年中重度特应性皮炎", "approval_country": "中国"},
        ],
    }
    agent._fill_missing_approval_dates([prod])
    assert len(calls) == 4
    assert all(ind.get("approval_date") for ind in prod["indications"])


def test_add_recent_indications_from_news_keeps_age_rows(monkeypatch):
    import agent
    from types import SimpleNamespace

    captured = {}
    search_queries = []

    def fake_search(*args, **kwargs):
        search_queries.append(args[0])
        return [{"title": "最新获批", "content": "新闻", "url": "https://www.keymedbio.com/news"}]

    monkeypatch.setattr(agent, "ds_search", fake_search)

    def fake_llm(*args, **kwargs):
        captured["prompt"] = args[0]
        return SimpleNamespace(indications=[
            SimpleNamespace(indication_short="结节性瘙痒",
                            indication_full="用于治疗成人中重度结节性瘙痒",
                            approval_date="2026-12-25"),
            SimpleNamespace(indication_short="特应性皮炎",
                            indication_full="用于治疗青少年中重度特应性皮炎",
                            approval_date="2026-10-15"),
            SimpleNamespace(indication_short="鼻炎",
                            indication_full="用于成人季节性过敏性鼻炎",
                            approval_date="2025-02-07"),
        ])

    monkeypatch.setattr(agent, "_call_llm", fake_llm)
    prod = {
        "generic_name": "某单抗注射液", "brand_name": "某商品名", "origin_type": "原研",
        "indications": [
            {"indication_short": "特应性皮炎", "indication_subtype": "特应性皮炎",
             "indication_full": "特应性皮炎本品用于治疗成人中重度特应性皮炎", "approval_country": "中国"},
            {"indication_short": "过敏性鼻炎", "indication_subtype": "季节性过敏性鼻炎",
             "indication_full": "季节性过敏性鼻炎本品用于成人季节性过敏性鼻炎", "approval_country": "中国"},
        ],
    }
    agent._add_recent_indications_from_news([prod], "某单抗注射液")
    assert search_queries == ["某商品名 最新获批适应症"]
    assert "已有适应症不要重复" in captured["prompt"]
    assert len(prod["indications"]) == 4
    assert any("青少年" in str(x.get("indication_full")) for x in prod["indications"])
    assert any("结节性痒疹" in str(x.get("indication_short")) or "结节性瘙痒" in str(x.get("indication_short"))
               for x in prod["indications"])
    assert not any(str(x.get("indication_full")) == "用于成人季节性过敏性鼻炎" for x in prod["indications"])
    agent._dedupe_product_indications(prod)
    subtypes = [str(x.get("indication_subtype") or "") for x in prod["indications"]]
    assert any("青少年" in s for s in subtypes)
    assert any("成人" in s for s in subtypes)


def test_dedupe_indications_merges_synonym_short_when_dict_off(monkeypatch):
    import agent

    monkeypatch.setattr(agent, "INDICATION_DICTS", False)
    prod = {
        "generic_name": "测试药",
        "indications": [
            {"indication_short": "鼻炎", "indication_subtype": "季节性过敏性鼻炎",
             "indication_full": "季节性过敏性鼻炎本品用于鼻用糖皮质激素治疗后控制不佳的患者。",
             "approval_country": "中国"},
            {"indication_short": "过敏性鼻炎", "indication_subtype": "季节性过敏性鼻炎",
             "indication_full": "本品用于鼻用糖皮质激素治疗后控制不佳的患者。",
             "approval_country": "中国", "approval_date": "2025-02-07"},
        ],
    }
    agent._dedupe_product_indications(prod)
    assert len(prod["indications"]) == 1


def test_approval_date_matches_disease_alias_and_age_population():
    from approval_dates import _disease_matches

    assert _disease_matches("12月25日获批，用于治疗结节性瘙痒", "成人中重度结节性痒疹")
    assert not _disease_matches("10月15日获批，用于青少年中重度特应性皮炎", "成人特应性皮炎")


def test_pdf_regex_prefix_and_vlm_plain_full_share_canonical_key():
    import agent

    plain = "本品用于鼻用糖皮质激素联合抗组胺药物治疗后症状控制不佳的成人中重度季节性过敏性鼻炎患者。"
    regex = {
        "indication_short": "季节性过敏性鼻炎",
        "indication_subtype": "季节性过敏性鼻炎",
        "indication_full": "季节性过敏性鼻炎" + plain,
    }
    vlm = {
        "indication_short": "过敏性鼻炎",
        "indication_subtype": "季节性过敏性鼻炎",
        "indication_full": plain,
    }
    assert agent._strip_leading_disease_prefix(regex) == plain
    assert agent._canonical_indication_full_key(regex) == agent._canonical_indication_full_key(vlm)
