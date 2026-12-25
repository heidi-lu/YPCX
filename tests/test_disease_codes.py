# -*- coding: utf-8 -*-
"""疾病编码字典匹配的定向测试（使用项目内置的 疾病编码.csv，不联网）。"""
from __future__ import annotations

from disease_codes import CODE_FILE, load_code_catalog, match_disease_code


def test_catalog_loaded():
    catalog = load_code_catalog()
    assert CODE_FILE.exists()
    assert len(catalog) > 30000
    assert catalog.by_name["哮喘"][0].code == "J45.900"


def test_exact_common_names():
    assert match_disease_code("哮喘")["code"] == "J45.900"
    assert match_disease_code("高血压")["code"] == "I10.x00x002"
    assert match_disease_code("2型糖尿病")["code"] == "E11.900"
    assert match_disease_code("支气管哮喘")["code"] == "J45.900x001"
    assert match_disease_code("帕金森病")["code"] == "G20.x00"


def test_alias_and_derived_matching():
    asthma = match_disease_code("过敏性哮喘")
    assert asthma["code"] == "J45.900" and asthma["name"] == "哮喘"

    lung = match_disease_code("肺癌")
    assert lung["code"] == "C34.900x001" and lung["name"] == "肺恶性肿瘤"

    liver = match_disease_code("原发性肝癌")
    assert liver["code"] == "C22.900" and liver["name"] == "肝恶性肿瘤"
    assert match_disease_code("肝细胞癌")["code"] == "C22.000"

    depression = match_disease_code("抑郁症")
    assert depression["code"] == "F32.900" and depression["name"] == "抑郁发作"


def test_no_unsafe_generic_match():
    # 脑出血不能被后缀匹配成泛化的“出血”（R58）
    assert match_disease_code("脑出血") is None
    assert match_disease_code("完全不存在的病名XYZ") is None
