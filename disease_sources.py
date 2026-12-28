"""疾病信息来源登记（不含指南）。

指南文档统一登记在 guideline_library.py，并作为疾病信息检索的优先来源；
本文件只登记非指南类疾病信息来源，百科和健康资讯站只作线索/科普补充。
"""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

DISEASE_SOURCES = [
    {
        "id": "china_cancer_age_2024_analysis",
        "name": "2024年中国人群恶性肿瘤发病与死亡年龄特征分析",
        "publisher": "中国肿瘤（中国医学科学院主办）",
        "year": 2026,
        "kind": "journal_article",
        "journal": "中国肿瘤",
        "volume": 35,
        "issue": 3,
        "pages": "163-171",
        "url": (
            "http://www.chinaoncology.cn/zgzl8/ch/reader/"
            "view_abstract.aspx?file_no=A202603001"
        ),
        "pdf_url": (
            "http://www.chinaoncology.cn/zgzl8/ch/reader/create_pdf.aspx"
            "?file_no=A202603001&flag=1&journal_id=zgzl8&year_id=2026"
        ),
        "doi": "10.11735/j.issn.1004-0242.2026.03.A001",
        "note": "原文论文，9页；不是国家癌症中心年度报告全文。",
    },
]

# 目前使用的网页来源，仅作线索/科普补充，不作为官方数据依据。
DISEASE_WEB_SOURCES = [
    {
        "id": "baidu_baike",
        "name": "百度百科",
        "url": "https://baike.baidu.com/",
        "kind": "secondary",
    },
    {
        "id": "cancer123",
        "name": "癌症123",
        "url": "https://www.cancer123.com/",
        "kind": "secondary",
    },
    {
        "id": "yixue",
        "name": "医学百科",
        "url": "https://www.yixue.com/",
        "kind": "secondary",
    },
    {
        "id": "sciconf_2026_cancer_report_summary",
        "name": "国家癌症中心刚刚发布：2026年全国癌症报告",
        "platform": "会务通学术会议服务平台",
        "published": "2026-09-03",
        "url": (
            "https://xue.sciconf.cn/infomation-detail"
            "?id=3B148431-7759-39A8-CD51-98EF98D4ACB4"
        ),
        "kind": "secondary_summary",
        "note": "转载总结，非原文；混有该论文核心数据以及2022/2020旧报告内容，仅作线索。",
    },
]

DISEASE_SOURCE_BY_ID = {source["id"]: source for source in DISEASE_SOURCES}


def local_path(source: dict) -> Path:
    """返回已归档非指南类来源的本地文件路径。"""
    if not source.get("file"):
        raise ValueError(f"来源没有本地归档文件: {source.get('id')}")
    return BASE_DIR / source["file"]


# 疾病编码匹配字典（用户 2026-12-24 提供）：国家医保局疾病编码目录，医保版 ICD-10 2.0 口径。
# 只用于“疾病编码”字段匹配；不是 ICD-11 编码。
DISEASE_CODE_SOURCE = {
    "id": "nhsa_icd10_2",
    "name": "国家医保局疾病编码目录（疾病编码.csv，ICD-10医保2.0版口径）",
    "publisher": "国家医疗保障局",
    "url": "https://code.nhsa.gov.cn/search.html?sysflag=80",
    "file": "data/disease_codes/疾病编码.csv",
    "encoding": "gb18030",
    "bytes": 4318017,
    "rows": 37289,
    "sha256": "3699c1b5b5b4f77e9be6af0f2efedca4b57b7a3da0a86d8ac1ac4ec2cc167ce8",
    "note": "由用户提供；按“主要编码”匹配；医保版 ICD-10 2.0 不是 ICD-11。",
}
