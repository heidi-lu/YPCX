"""病名同义/变体表：同一份 medical_aliases.json 只解析一次。

- ALIASES_DICT：别名 -> 规范名（agent 用于病名归一）
- DISEASE_ALIASES：规范名 -> 别名列表（main 用于医保条款匹配）
- DISEASE_VARIANTS：10 条结构性变体（截断/缩写），不是完整同义词库
"""
import json
import logging
import os
import re

logger = logging.getLogger(__name__)

_ALIASES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "medical_aliases.json")

ALIASES_DICT: dict[str, str] = {}
DISEASE_ALIASES: dict[str, list[str]] = {}
ABBREVIATIONS: dict[str, str] = {}

if os.path.exists(_ALIASES_PATH):
    try:
        with open(_ALIASES_PATH, "r", encoding="utf-8") as f:
            _raw = json.load(f)
        for standard_name, data in _raw.items():
            ALIASES_DICT[standard_name.lower()] = standard_name
            aliases = [str(a) for a in data.get("aliases", []) if a]
            abbrs = [str(a) for a in data.get("abbreviations", []) if a]
            DISEASE_ALIASES[standard_name] = aliases + abbrs
            for alias in aliases + abbrs:
                ALIASES_DICT[alias.lower()] = standard_name
            for abbr in abbrs:
                ABBREVIATIONS[abbr] = standard_name
                ABBREVIATIONS[abbr.lower()] = standard_name
        logger.info(f"✅ 医学字典加载成功，共 {len(ALIASES_DICT)} 个同义词映射。")
    except Exception as e:
        logger.error(f"❌ 医学字典加载失败: {e}")

# 长的缩写先替换，避免 NSCLC 被 SCLC 规则误伤
ABBREVIATIONS = dict(sorted(ABBREVIATIONS.items(), key=lambda kv: -len(kv[0])))

# 截断/缩写类变体；不再把 非小细胞肺癌/小细胞肺癌 都映射成“肺癌”（会互相覆盖）
DISEASE_VARIANTS: dict[str, tuple[str, ...]] = {
    "肝癌": ("肝细胞癌",),
    "肝细胞癌": ("肝癌",),
    "头颈鳞癌": ("头颈",),
    "头颈部鳞状细胞癌": ("头颈",),
    "恶性胸膜间皮瘤": ("间皮瘤",),
    "尿路上皮癌": ("尿路上皮",),
    "胃癌": ("胃或胃食管",),
    "食管癌": ("食管",),
    "非小细胞肺癌": ("NSCLC",),
    "小细胞肺癌": ("SCLC",),
}


# ===== 疾病大类（简称取大类，具体病名放分型）=====
# 中文里最后一个词才是名词，前面都是定语：非小细胞肺癌 → 肺癌、
# 成人慢性淋巴细胞白血病 → 白血病、套细胞淋巴瘤 → 淋巴瘤。
# 这里只做「结构性」收缩，不引入同义词库（INDICATION_DICTS=off 时也要生效）。
_ORGAN_CANCERS = (
    "肺", "肝", "胃", "食管", "结直肠", "结肠", "直肠", "乳腺", "宫颈", "卵巢", "前列腺",
    "膀胱", "肾", "胰腺", "鼻咽", "头颈", "甲状腺", "皮肤", "脑", "骨", "胆囊", "胆管",
    "输尿管", "子宫内膜", "外阴", "睾丸", "肾上腺", "胸腺", "喉", "口腔", "舌",
)
_MAJOR_CLASS_SUFFIXES = (
    "白血病", "淋巴瘤", "骨髓瘤", "巨球蛋白血症", "骨髓增生异常综合征",
    "间皮瘤", "黑色素瘤", "神经母细胞瘤", "软组织肉瘤", "肉瘤",
)


def major_class(name: str) -> str:
    """取疾病大类：非小细胞肺癌 → 肺癌；三阴性乳腺癌 → 乳腺癌；套细胞淋巴瘤 → 淋巴瘤。

    认不出来（不是癌/瘤/病这类结构）就返回空串，调用方保持原值。
    """
    text = str(name or "").strip()
    # 「慢性淋巴细胞白血病（CLL）」先去掉尾巴上的缩写括号，否则匹配不到 白血病
    text = re.sub(r"[（(][^）)]*[）)]\s*$", "", text).strip()
    if len(text) < 2:
        return ""
    for suffix in _MAJOR_CLASS_SUFFIXES:
        if text.endswith(suffix):
            return suffix
    if text.endswith("癌"):
        # 「非小细胞肺癌」「肝细胞癌」「食管鳞状细胞癌」——取原文里最先出现的器官 + 癌
        for organ in _ORGAN_CANCERS:
            if organ in text:
                return organ + "癌"
        return ""
    return ""
