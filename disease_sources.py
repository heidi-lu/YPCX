"""疾病信息来源登记。

官方指南作为疾病信息的优先来源；百科和健康资讯站只作线索/科普补充。
本地 PDF 存放在 data/guidelines/nhc/，用于后续疾病信息抽取与来源追溯。
"""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
NHC_GUIDELINE_DIR = BASE_DIR / "data" / "guidelines" / "nhc"

DISEASE_SOURCES = [
    {
        "id": "nhc_primary_liver_cancer_2026",
        "name": "原发性肝癌诊疗指南（2026年版）",
        "publisher": "国家卫生健康委员会",
        "year": 2026,
        "kind": "official_guideline",
        "url": (
            "https://www.nhc.gov.cn/yzygj/c100067/202604/"
            "3371c9cb2f7f4f55b18c709ff2c53ab8/files/"
            "%E5%8E%9F%E5%8F%91%E6%80%A7%E8%82%9D%E7%99%8C%E8%AF%8A%E7%96%97"
            "%E6%8C%87%E5%8D%97%EF%BC%882026%E7%89%88%EF%BC%89.pdf"
        ),
        "file": "data/guidelines/nhc/2026_原发性肝癌诊疗指南.pdf",
        "bytes": 11480781,
        "pages": 226,
        "sha256": "7e2d0e76ac7b5a9f773b25316f5e0e34c8fc4a338303cb95a6774732c084688f",
    },
    {
        "id": "nhc_rare_diseases_2025",
        "name": "86个罕见病病种诊疗指南（2025年版）",
        "publisher": "国家卫生健康委员会",
        "year": 2025,
        "kind": "official_guideline",
        "url": (
            "https://www.nhc.gov.cn/yzygj/c100068/202507/"
            "5b3f41180a42465eb9eec34597bacaf2/files/"
            "86%E4%B8%AA%E7%BD%95%E8%A7%81%E7%97%85%E7%97%85%E7%A7%8D"
            "%E8%AF%8A%E7%96%97%E6%8C%87%E5%8D%97%EF%BC%882025%E5%B9%B4%E7%89%88"
            "%EF%BC%89-20250709181724664.pdf"
        ),
        "file": "data/guidelines/nhc/2025_86个罕见病病种诊疗指南.pdf",
        "bytes": 15611195,
        "pages": 517,
        "sha256": "d03fe69585320fea7938bf85bea9ec346a3d5d7671c7d8627fff8393679bbfef",
    },
    {
        "id": "nhc_cerebrovascular_disease_2024",
        "name": "脑血管病防治指南（2024年版）",
        "publisher": "国家卫生健康委员会",
        "year": 2024,
        "kind": "official_guideline",
        "url": (
            "https://www.nhc.gov.cn/ylyjs/zcwj/202412/"
            "ba037e931fff4870930f65ff667ea9ed/files/1736390751587_80714.pdf"
        ),
        "file": "data/guidelines/nhc/2024_脑血管病防治指南.pdf",
        "bytes": 420849,
        "pages": 30,
        "sha256": "2e2ad076b9e263f2885e6ca97017419b025086b19c1bf6ba6eb74fb1347be9b8",
    },
    {
        "id": "china_lymphoma_guideline_2026",
        "name": "中国淋巴瘤诊疗指南（2026版）",
        "publisher": (
            "中国医疗保健国际交流促进会肿瘤内科学分会、"
            "中国抗癌协会淋巴瘤专业委员会、中国医师协会肿瘤医师分会"
        ),
        "year": 2026,
        "kind": "official_guideline",
        "journal": "中华肿瘤杂志",
        "volume": 48,
        "issue": 3,
        "page_range": "263-309",
        "doi": "10.3760/cma.j.cn112152-20250605-00260",
        "url": (
            "https://www.hasyy.cn/Uploads/File/20260805/"
            "20260805152813016_255b771b1b8aaf3d.pdf"
        ),
        "file": "data/guidelines/nhc/2026_中国淋巴瘤诊疗指南.pdf",
        "bytes": 6436027,
        "pages": 47,
        "sha256": "950c93c8241614e1d7f274762fe9b5b88051742031d48d29a2636e1cc45ebfc3",
        "note": "三个全国性学会联合发布的诊疗指南，刊于中华肿瘤杂志2026年3月第48卷第3期；医院官网转载的期刊版PDF，全文文字可解析。",
    },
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
    """返回已归档官方指南的本地 PDF 路径。"""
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
