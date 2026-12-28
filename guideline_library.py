"""指南库：指南文档的独立登记与本地归档。

诊疗指南、防治指南等指导性文件统一登记在这里；非指南类的疾病信息来源
（期刊论文、网页等）仍登记在 disease_sources.py。
本地 PDF 存放在 data/guidelines/ 下，用于疾病信息抽取、指南推荐结构化与来源追溯。
"""
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
GUIDELINE_DIR = BASE_DIR / "data" / "guidelines"

GUIDELINES = [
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
        "id": "caca_breast_cancer_guideline_2027",
        "name": "中国抗癌协会乳腺癌诊治指南与规范（2027年版）",
        "publisher": "中国抗癌协会乳腺癌专业委员会、中华医学会肿瘤学分会乳腺肿瘤学组",
        "year": 2026,
        "edition_year": 2027,
        "kind": "official_guideline",
        "journal": "中国癌症杂志",
        "volume": 36,
        "issue": 12,
        "page_range": "1-102",
        "doi": "10.19401/j.cnki.1007-3639.2026.12.010",
        "url": (
            "https://www.china-oncology.com/previewFile?"
            "name=%E4%B8%AD%E5%9B%BD%E6%8A%97%E7%99%8C%E5%8D%8F%E4%BC%9A%E4%B9%B3%E8%85%BA%E7%99%8C%E8%AF%8A%E6%B2%BB%E6%8C%87%E5%8D%97%E4%B8%8E%E8%A7%84%E8%8C%83%EF%BC%882027%E5%B9%B4%E7%89%88%EF%BC%89"
            "&fileName=%E4%B8%AD%E5%9B%BD%E6%8A%97%E7%99%8C%E5%8D%8F%E4%BC%9A%E4%B9%B3%E8%85%BA%E7%99%8C%E8%AF%8A%E6%B2%BB%E6%8C%87%E5%8D%97%E4%B8%8E%E8%A7%84%E8%8C%83%EF%BC%882027%E5%B9%B4%E7%89%88%EF%BC%89"
            "&id=126723831&type=pdf&lang=zh"
        ),
        "file": "data/guidelines/society/2027_中国抗癌协会乳腺癌诊治指南与规范.pdf",
        "bytes": 3059372,
        "pages": 102,
        "sha256": "1c293df3bd98cfe52d17f3ffec2b082f4824b20c74487252be9b53fd6705bfab",
        "note": "中国抗癌协会乳腺癌专业委员会、中华医学会肿瘤学分会乳腺肿瘤学组制定；中国癌症杂志2026年36卷12期，2027年版；网页预览内嵌PDF，正文102页，文本层可解析。",
    },
]

GUIDELINE_BY_ID = {guideline["id"]: guideline for guideline in GUIDELINES}


def local_path(guideline: dict) -> Path:
    """返回指南库中已归档指南的本地 PDF 路径。"""
    if not guideline.get("file"):
        raise ValueError(f"指南没有本地归档文件: {guideline.get('id')}")
    return BASE_DIR / guideline["file"]
