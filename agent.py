import json, re, time, logging, os, hashlib, unicodedata
from datetime import datetime, timedelta
from typing import List, Optional
from pydantic import BaseModel, Field
import pymupdf
import requests

from config import redis_client, INDICATION_MODE, INDICATION_DICTS, LLM_INDICATION_MODEL, LLM_INDICATION_THINKING
from scheduler import DrugDataScheduler
from nhsa_crawler import find_drug_files
from deepseek_search import search as ds_search
from skill_vision_parser import (
    extract_medical_pdf_vision,
    _extract_new_indication_dates,
    _extract_pdf_key_info,
)
from approval_dates import resolve_from_hits, resolve_indication_approval_date
from disease_terms import ABBREVIATIONS, ALIASES_DICT, DISEASE_ALIASES, DISEASE_VARIANTS
from indication_regex import (
    extract_approval_dates,
    extract_dosage_from_manual_pdf,
    extract_indications_from_manual_pdf,
    extract_indications_from_pdf,
    is_complete_indication_text,
    disease_short_from_full,
    looks_like_short_fragment,
    strip_short_patient_tail,
)
from radical_equiv import RADICAL_EQUIV
import llm_client
import indication_llm
import source_snapshot
import usage_store
import baike_source
import browser_search
import cde_source
import catalog_source
import dxy_source
import nmpa_source
import ypk39_source
import yixue_source

logger = logging.getLogger(__name__)
scheduler = DrugDataScheduler(redis_client)
FILE_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0 Safari/537.36"}
MAX_PRODUCTS = 20

# ================= 加载原研厂家字典 =================
ORIGIN_MFR_MAPPING = {} 
if os.path.exists("origin_manufacturers.json"):
    try:
        with open("origin_manufacturers.json", "r", encoding="utf-8") as f:
            raw_mfrs = json.load(f)
            for standard_name, aliases in raw_mfrs.items():
                ORIGIN_MFR_MAPPING[standard_name.lower()] = standard_name
                for alias in aliases:
                    ORIGIN_MFR_MAPPING[alias.lower()] = standard_name
        logger.info(f"✅ 原研厂家字典加载成功，共 {len(ORIGIN_MFR_MAPPING)} 个别名映射。")
    except Exception as e:
        logger.error(f"❌ 原研厂家字典加载失败: {e}")

def _clean_brand_name(raw: str) -> str:
    if not raw: return ""
    b = re.sub(r'[®™]', '', str(raw)).strip()
    if re.search(r'[^\w\u4e00-\u9fa5\-\s]', b): return ""
    if len(b) % 2 == 0:
        half = len(b) // 2
        if b[:half] == b[half:]:
            b = b[:half]
    return b

PLACEHOLDER_MANUFACTURERS = {
    "上市许可持有人", "上市许可持有人（授权企业）", "企业名称", "授权企业",
    "生产企业", "MAH", "未提及", "未知", "暂无",
}


_MFR_LEGAL_TOKENS = (" ag", " ltd", " inc", " gmbh", " s.a.", " sa", " co", " kg", " plc",
                     " bv", " nv", " srl", " s.p.a.", " spa", " corp", " corporation", " company")


def _match_origin_manufacturer(text: str) -> str:
    """把「Roche Pharma (Schweiz) AG」「Genentech Inc.」这种英文全称对回「罗氏」。

    只在真正命中的时候返回中文标准名；对不上返回空。
    """
    if not text or not ORIGIN_MFR_MAPPING:
        return ""
    low = re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", " ", str(text).lower())
    low = re.sub(r"\s+", " ", low).strip()
    if not low:
        return ""
    if low in ORIGIN_MFR_MAPPING:
        return ORIGIN_MFR_MAPPING[low]
    # 去掉法人后缀再试（roche pharma ag → roche pharma）
    trimmed = low
    for token in _MFR_LEGAL_TOKENS:
        if trimmed.endswith(token.strip()):
            trimmed = trimmed[: -len(token.strip())].strip()
            break
    if trimmed and trimmed in ORIGIN_MFR_MAPPING:
        return ORIGIN_MFR_MAPPING[trimmed]
    # 最后一个字：别名整体出现在里面（roche pharma schweiz ag 命中 roche pharma）
    for alias, standard_name in sorted(ORIGIN_MFR_MAPPING.items(), key=lambda kv: -len(kv[0])):
        if alias and alias in low:
            return standard_name
    return ""


def normalize_manufacturer(mfr: str) -> str:
    """修复截断的法人后缀，再统一简化为“泰州迈博太科”这种短名；英文全称先对回中文。"""
    if not mfr:
        return ""
    original = str(mfr).strip()
    if original in PLACEHOLDER_MANUFACTURERS:
        return ""
    # 「————」「------」这种占位符也当空值
    if re.fullmatch(r"[-—－_\s]+", original):
        return ""
    mapped = _match_origin_manufacturer(original)
    if mapped:
        return mapped
    res = re.sub(r'[（(].*?[）)]', '', original).strip()
    mapped = _match_origin_manufacturer(res)
    if mapped:
        return mapped
    # PDF/LLM 常见截断：有限公 / 有限责任公 / 股份有限公
    repairs = [
        ("股份有限公", "股份有限公司"),
        ("有限责任公", "有限责任公司"),
        ("有限公", "有限公司"),
    ]
    for broken, full in repairs:
        if res.endswith(broken):
            res = res[:-len(broken)] + full
            break
    suffixes = ["股份有限公司", "有限责任公司", "有限公司", "集团", "分公司", "制药", "药业"]
    for suffix in suffixes:
        res = res.replace(suffix, "")
    res = res.strip(" ，,;；")
    mapped = _match_origin_manufacturer(res)
    if mapped:
        return mapped
    return res if res else original


def _is_chinese_brand(brand: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fa5]", str(brand or "")))


def normalize_specification(value: str) -> str:
    text = re.sub(r"\s+", "", str(value or ""))
    text = text.replace("（", "(").replace("）", ")")
    text = re.sub(r"\)+", ")", text)
    text = re.sub(r"\(+", "(", text)
    return text


def _local_simplify_manufacturer(mfr: str) -> str:
    return normalize_manufacturer(mfr)


# PDF 文本层会把「马/胶」这类字映射到部首/扩展A 码位（⻢ U+2EE2、㬵 U+3B35）。
# 部首补充区用 Unicode EquivalentUnifiedIdeograph 官方表统一归一；㬵 不是部首字，
# 用 Unihan 的 kSpoofingVariant（㬵 → 胶）作为例外保留。
_VARIANT_CHARS = str.maketrans({"⻢": "马", "㬵": "胶"})
_NHI_NAME_LIST: list[str] | None = None
_NHI_NAME_SET: set[str] = set()


def _nhi_generic_names() -> list[str]:
    """医保字典里的通用名（去掉「|剂型」后缀），用来纠正异体字。"""
    global _NHI_NAME_LIST
    if _NHI_NAME_LIST is None:
        names: list[str] = []
        try:
            with open("nhi_dictionary.json", "r", encoding="utf-8") as f:
                data = json.load(f)
            names = list(dict.fromkeys(str(k).split("|")[0] for k in data if k))
        except Exception as exc:  # noqa: BLE001
            logger.warning("医保字典读取失败，跳过药名纠字: %s", exc)
        _NHI_NAME_LIST = names
        _NHI_NAME_SET.clear()
        _NHI_NAME_SET.update(names)
    return _NHI_NAME_LIST


def _one_char_off(left: str, right: str) -> bool:
    if len(left) != len(right):
        return False
    return sum(1 for a, b in zip(left, right) if a != b) == 1


def variant_normalized_name(name: str) -> str:
    """只做「编码层归一」：NFKC + Unicode 部首等价表 + 㬵 例外。

    绝不做「差一个字就照字典改」那种猜测 —— 之前那条规则把「奥拉帕利」改成了
    「尼拉帕利」（俩都是合法药名，只差一个字）。
    """
    text = unicodedata.normalize("NFKC", str(name or ""))
    text = text.translate(_VARIANT_CHARS)
    return "".join(chr(RADICAL_EQUIV.get(ord(ch), ord(ch))) for ch in text)


def canonical_drug_name(name: str) -> str:
    """兼容旧调用：只做编码层归一，不改语义（字典不再参与改名）。"""
    return variant_normalized_name(name)

def _validate_date(date_str: str) -> str:
    """统一成 YYYY-MM 或 YYYY-MM-DD；非法/未来日期返回空（方案 A：宁可不写）。"""
    if not date_str:
        return ""
    m = re.search(r"(\d{4})\D{0,3}(\d{1,2})(?:\D{0,3}(\d{1,2}))?", str(date_str))
    if not m:
        return ""
    year, month = int(m.group(1)), int(m.group(2))
    day = int(m.group(3)) if m.group(3) else 0
    now = datetime.now()
    if not 1990 <= year <= now.year:
        return ""
    if not 1 <= month <= 12:
        return ""
    if day:
        if not 1 <= day <= 31 or (year, month, day) > (now.year, now.month, now.day):
            return ""
        return f"{year:04d}-{month:02d}-{day:02d}"
    if (year, month) > (now.year, now.month):
        return ""
    return f"{year:04d}-{month:02d}"

def _clean_disease_name(raw: str) -> str:
    if not raw: return ""
    cleaned = re.sub(r'【.*?】', '', str(raw)).strip()
    cleaned = re.sub(r'[（(][^）)]*[）)]', '', cleaned)
    cleaned = re.sub(r'^(降低|存在|疾病进展|风险的|用于|治疗|适用于|用于治疗|用于成人|儿童|IgE介导的|拟新增|新增)', '', cleaned).strip()
    cleaned = cleaned.split('。')[0].split('；')[0].split(';')[0].strip()
    return cleaned.strip()

BRACKET_NO = re.compile(r"(?:【|\[)\s*(\d+)\s*(?:】|\])")
LINE_NO = re.compile(r"(?m)^\s*(\d+)\s*[、.．]\s*")


def _split_numbered_sections(text: str) -> list[str]:
    """只按编号拆分；【1】/[1] 优先，行首 1、2、 次之；其它情况原样返回。"""
    raw = str(text or "").strip()
    if not raw:
        return []
    bracket_count = len(BRACKET_NO.findall(raw))
    if bracket_count >= 2:
        parts = re.split(r"(?=(?:【|\[)\s*\d+\s*(?:】|\]))", raw)
        return [p.strip() for p in parts if p.strip()]
    line_count = len(LINE_NO.findall(raw))
    if line_count >= 2:
        parts = re.split(r"(?m)(?=^\s*\d+\s*[、.．]\s*)", raw)
        return [p.strip() for p in parts if p.strip()]
    return [raw]


def _short_from_numbered_section(part: str) -> str:
    text = re.sub(r"^(?:【|\[)\s*\d+\s*(?:】|\])", "", part).strip()
    text = re.sub(r"^\s*(?:[（(]?\d+\s*[)）.、．:：]|[①②③④⑤⑥⑦⑧⑨⑩])", "", text).strip()
    # 取“本品/用于/适用/联合/（”之前的病名
    text = re.split(r"(?:本品|用于|适用|联合|（|\()", text, maxsplit=1)[0].strip()
    text = re.sub(r"\s+", "", text)
    return _clean_disease_name(text)


def _split_numbered_indications(indications: list[dict]) -> list[dict]:
    """保留原有拆分结果；只有当全文里出现多个编号段时才再拆。"""
    result = []
    seen = set()
    for ind in indications:
        full = ind.get("indication_full") or ind.get("indication_short") or ""
        parts = _split_numbered_sections(full)
        if len(parts) <= 1:
            result.append(ind)
            continue
        from_pdf = bool(ind.get("_from_pdf"))
        for part in parts:
            short = _short_from_numbered_section(part)
            if not short:
                continue
            key = (short, str(ind.get("specification", "")))
            if key in seen and not from_pdf:
                continue
            seen.add(key)
            row = dict(ind)
            row["indication_short"] = short
            row["indication_full"] = re.sub(r"\s+", " ", part).strip()
            # 合并全文只有一个获批时间，拆开后无法判断属于哪条：按方案 A 留空，避免逐个串日期
            row["approval_date"] = ""
            result.append(row)
    return result


def _strength_from_text(text: str) -> str:
    """Only accept a strength when the indication text mentions exactly one."""
    values = re.findall(r"\d+(?:\.\d+)?\s*(?:mg|g|μg|ug|ml|mL|IU|万IU)", str(text or ""))
    values = list(dict.fromkeys(v.replace(" ", "") for v in values))
    return values[0] if len(values) == 1 else ""


def _judge_origin_by_reg(reg_cat: str) -> str:
    """通过注册分类硬明细判断"""
    if not reg_cat: return ""
    clean_reg = str(reg_cat).replace(" ", "")
    matches = re.findall(r'(\d(?:\.\d)?类)', clean_reg)
    
    if not matches:
        if "创新" in clean_reg or "原研" in clean_reg: return "原研"
        if "仿制" in clean_reg or "类似药" in clean_reg: return "仿制"
        return ""
        
    cls = matches[0]
    
    # 治疗用生物制品明细
    if "生物制品" in clean_reg:
        if cls in ["1类", "3.1类", "3.2类"]:
            return "原研"
        if cls in ["2类", "2.1类", "2.2类", "2.3类", "2.4类"]:
            return "改良型新药"
        if cls == "3.3类":
            return "仿制"
    # 化学药明细
    else:
        if cls in ["1类", "5.1类"]:
            return "原研"
        if cls in ["2类", "2.1类", "2.2类", "2.3类", "2.4类"]:
            return "改良型新药"
        if cls in ["3类", "4类", "5.2类"]:
            return "仿制"
        
    return ""

def _normalize_disease_with_dict(raw_name: str) -> str:
    if not INDICATION_DICTS:
        return str(raw_name or "").strip()
    short = _clean_disease_name(raw_name)
    if not short: return ""
    # 别名字典会把两者都归一成“肺癌”；亚型必须保留，否则 SCLC/NSCLC 无法区分
    if "非小细胞肺癌" in short:
        return "非小细胞肺癌"
    if "小细胞肺癌" in short:
        return "小细胞肺癌"
    s_low = short.lower()

    if s_low in ALIASES_DICT: return ALIASES_DICT[s_low]

    best_match_std = None
    max_len = 0
    for alias, standard in ALIASES_DICT.items():
        if re.fullmatch(r'[a-z0-9\-]+', alias):
            if re.search(rf'(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])', s_low):
                return standard
        else:
            if alias in s_low and len(alias) > max_len:
                max_len = len(alias)
                best_match_std = standard

    if best_match_std: return best_match_std
    return short

def _normalize_dosage_form(raw_form: str) -> str:
    if not raw_form: return "注射剂"
    if "注射" in raw_form or "针" in raw_form: return "注射剂"
    if "片" in raw_form: return "片剂"
    if "胶囊" in raw_form: return "胶囊"
    if "口服液" in raw_form or "液体" in raw_form: return "口服液体剂"
    if "颗粒" in raw_form: return "颗粒剂"
    if "植入" in raw_form or str(raw_form).strip() == "装置": return "植入剂"
    return str(raw_form).strip()

# ================= 模型定义（修复 NoneType 报错） =================
class DosageParseResult(BaseModel):
    dosage_single: str | None = ""
    frequency: str | None = ""
    route: str | None = ""
    duration: str | None = ""

class BaseInfoResult(BaseModel):
    brand_name: str | None = ""
    products: List[dict] = Field(default_factory=list)

class WebPatchResult(BaseModel):
    china_listing_date: str | None = ""
    source: str | None = ""
    indications: List[dict] = Field(default_factory=list)
    overseas_indications: List[dict] = Field(default_factory=list)


class WebBaseInfoResult(BaseModel):
    """没有任何官方申报材料时，用网搜建档（只取基础信息 + 全部适应症）。"""
    brand_name: str | None = ""
    manufacturer: str | None = ""
    china_listing_date: str | None = ""
    source: str | None = ""
    indications: List[dict] = Field(default_factory=list)

class BrandByIndicationItem(BaseModel):
    indication_short: str | None = ""
    brand_name: str | None = ""
    manufacturer: str | None = ""

class BrandByIndicationResult(BaseModel):
    indications: List[BrandByIndicationItem] = Field(default_factory=list)

class BrandFromMetaResult(BaseModel):
    brand_names: List[str] = Field(default_factory=list)
    manufacturer: str | None = ""
    evidence: str | None = ""

class DosageTextResult(BaseModel):
    dosage_full: str | None = ""

class GenericItem(BaseModel):
    brand_name: str | None = ""
    manufacturer: str | None = ""
    approval_date: str | None = ""

class GenericsResult(BaseModel):
    generics: List[GenericItem] = Field(default_factory=list)

class PriceResult(BaseModel):
    price_market: str | None = ""
    price_date: str | None = ""
    source: str | None = ""

class BrandMatchResult(BaseModel):
    """问「这个商品名对应的通用名是什么」，顺带留原文证据（不再用 yes/no 的引导式提问）。"""
    generic_name: str | None = ""
    evidence: str | None = ""
    match: bool = False

class ShortIndicationItem(BaseModel):
    index: int = 0
    indication_short: str | None = ""

class ShortIndicationResult(BaseModel):
    items: List[ShortIndicationItem] = Field(default_factory=list)

# ================= LLM 调用封装 =================
def _regex_dosage_fields(text: str) -> dict:
    text = str(text or "")
    route = ""
    m_route = re.search(r"(静脉输注|静脉滴注|静脉给药|皮下注射|肌内注射|口服)", text)
    if m_route:
        route = m_route.group(1)

    dose = ""
    for pattern in (
        r"(?:推荐剂量为|推荐剂量|单次剂量为|每次)\s*([0-9.]+\s*(?:mg|g|μg|ug|ml|mL)(?:\s*/\s*(?:kg|m2|次))?)",
        r"([0-9.]+\s*(?:mg|g|μg|ug|ml|mL)(?:\s*/\s*(?:kg|m2))?)\s*/\s*次",
    ):
        m = re.search(pattern, text)
        if m:
            dose = re.sub(r"\s+", " ", m.group(1)).strip()
            break

    frequency = ""
    m_freq = re.search(
        r"(每\s*\d+\s*周\s*(?:给药)?\s*\d+\s*次|每\s*\d+\s*日\s*\d+\s*次|每日\s*\d+\s*次|每周\s*\d+\s*次|每\s*\d+\s*周一次)",
        text,
    )
    if m_freq:
        frequency = re.sub(r"\s+", "", m_freq.group(1))
        frequency = re.sub(r"每(\d+)周给药(\d+)次", r"每\1周给药\2次", frequency)

    duration = ""
    m_dur = re.search(r"(直至疾病进展[^。；;]*|共给药[^。；;]*|持续用药[^。；;]*)", text)
    if m_dur:
        duration = m_dur.group(1).strip()

    return {"dosage_single": dose, "frequency": frequency, "route": route, "duration": duration}


def _parse_dosage_fields(dosage_text: str) -> dict:
    if not dosage_text:
        return {}
    parsed = _regex_dosage_fields(dosage_text)
    if all(parsed.get(k) for k in ("dosage_single", "frequency", "route")):
        return parsed
    prompt = f"""提取用药信息。输出JSON：{{"dosage_single": "", "frequency": "", "route": "", "duration": ""}}
原文没写就填空字符串，严禁输出 null。
原文：{dosage_text}"""
    res = _call_llm(prompt, DosageParseResult, stage="dosage")
    if res:
        for key, value in res.model_dump().items():
            if not parsed.get(key) and value:
                parsed[key] = value
    return parsed


def _call_llm(prompt, schema_cls, timeout=40, stage="extract"):
    """统一走 llm_client：传输层重试在 client 内，这里只负责 JSON 解析重试。"""
    for att in range(3):
        result = llm_client.chat(
            [{"role": "user", "content": prompt}],
            stage=stage,
            json_mode=True,
            timeout=timeout,
            max_attempts=1,
        )
        if not result:
            continue
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", result.text.strip(), flags=re.MULTILINE)
        # 强杀字符串形式的 "null" 和 "None"
        text = text.replace('"null"', '""').replace('"None"', '""')
        try:
            return schema_cls.model_validate(json.loads(text))
        except Exception as exc:
            logger.warning(f"❌ [LLM JSON] 第{att + 1}次解析失败 | {exc}")
            time.sleep(1)
    return None

def _is_plausible_brand(brand: str) -> bool:
    text = str(brand or "").strip()
    if not text or len(text) > 6:
        return False
    if text.endswith("单抗") or "注射液" in text or "片" in text:
        return False
    return True


_OFFICIAL_BRAND_CACHE: dict[str, set[str]] = {}


def _norm_brand(value: str) -> str:
    return re.sub(r"[®™\s（）()·]", "", str(value or "")).lower()


def _same_generic(left: str, right: str) -> bool:
    """「奥拉帕利片」和「奥拉帕利」算同一个；「氟唑帕利胶囊」和「奥拉帕利」不算。"""
    def core(value: str) -> str:
        text = re.sub(r"[®™\s（）()]", "", str(value or ""))
        return nmpa_source._core(text) or text
    a, b = core(left), core(right)
    if not a or not b:
        return False
    return a == b or a in b or b in a


def _official_brand_names(generic: str) -> set[str]:
    """NMPA 官方记录里这个通用名对应的商品名集合（境外一条 + 境内逐家）。"""
    key = nmpa_source._core(generic) or str(generic or "")
    if not key:
        return set()
    if key in _OFFICIAL_BRAND_CACHE:
        return _OFFICIAL_BRAND_CACHE[key]
    names: set[str] = set()
    try:
        hit = nmpa_source.lookup(generic) or {}
        if hit.get("brand_name"):
            names.add(_norm_brand(hit["brand_name"]))
    except Exception:  # noqa: BLE001
        pass
    try:
        for row in nmpa_source.list_domestic(generic) or []:
            if row.get("brand_name"):
                names.add(_norm_brand(row["brand_name"]))
    except Exception:  # noqa: BLE001
        pass
    if names:
        _OFFICIAL_BRAND_CACHE[key] = names
    return names


def _brand_matches_generic(generic: str, brand: str) -> bool:
    """确认商品名真的是这个通用名的：不再问「是不是」，而是问「它是哪个通用名的」。

    踩过的坑：搜「奥拉帕利 中文商品名」会搜出别的 PARP 抑制剂的品牌（艾瑞颐=氟唑帕利），
    以前用「【X】是不是【Y】的商品名」这种引导式提问，大模型一律答是。
    """
    if not generic or not brand:
        return False
    official = _official_brand_names(generic)
    if brand and _norm_brand(brand) in official:
        return True
    hits = ds_search(f"{brand} 商品名 通用名 成分 说明书", 3)
    if not hits:
        return False
    prompt = f"""资料里商品名【{brand}】对应的通用名是什么？只输出 JSON：
{{"generic_name": "资料里明确写出的通用名，没有就留空", "evidence": "同时出现商品名和通用名的那句话"}}
不要根据英文名猜，不要用你没有在资料里看到的对应关系。资料：{hits}"""
    result = _call_llm(prompt, BrandMatchResult, stage="brand")
    claimed = str(getattr(result, "generic_name", "") or "") if result else ""
    evidence = str(getattr(result, "evidence", "") or "") if result else ""
    if not claimed:
        logger.info("🌐 品牌校验未通过（资料没说它是谁的）: %s / %s", generic, brand)
        return False
    # 证据必须真的出现在资料里、并且同时含商品名和通用名
    if evidence and not (_hits_contain(hits, brand) and _hits_contain(hits, evidence)):
        logger.info("🌐 品牌校验未通过（证据对不上原文）: %s / %s", generic, brand)
        return False
    if not _same_generic(claimed, generic):
        logger.info("🌐 品牌校验未通过: %s ≠ %s（%s 实际是 %s 的商品名）",
                    brand, generic, brand, claimed)
        return False
    return True


def _regex_short_cleanup(products: list[dict]) -> None:
    """只做正则简称清洗，不调用大模型。"""
    for prod in products:
        for ind in prod.get("indications", []):
            if ind.get("_llm_normalized"):
                continue
            full = str(ind.get("indication_full", "")).strip()
            short = str(ind.get("indication_short", "")).strip()
            m = re.match(r"^(?:【\d+】|\[\d+\]|[（(]?\d+\s*[)）.、:：]|[①②③④⑤⑥⑦⑧⑨⑩])\s*([^本品用联（(：:]{2,20})", full)
            if m and re.search(r"(癌|瘤|病|综合征|肌无力)", m.group(1)):
                short = m.group(1).strip()
            short = short.strip("：:，,、；;。 ")
            for prefix in ("成人", "儿童", "老年", "儿科", "婴幼儿"):
                if short.startswith(prefix) and len(short) > len(prefix) + 1:
                    short = short[len(prefix):]
            for prefix in ("复发或转移性", "不可切除或晚期", "不可切除或转移性", "局部晚期或转移性", "晚期", "经典型"):
                if short.startswith(prefix):
                    short = short[len(prefix):]
            # 先替换更长的“非鳞状…”，否则会得到“非非小细胞肺癌”
            short = short.replace("非鳞状非小细胞肺癌", "非小细胞肺癌")
            short = short.replace("鳞状非小细胞肺癌", "非小细胞肺癌")
            short = re.sub(r"^(?:食管)?鳞状细胞癌$", "食管癌", short)
            short = re.sub(r"^胃(?:或|及)胃食管(?:交界处|结合部)腺癌$", "胃癌", short)
            short = re.sub(r"[（(].*?[）)]", "", short).strip()
            short = strip_short_patient_tail(short)
            # 简称只保留病名：逗号后面的“既往接受…/一线治疗”属于限定语
            short = re.split(r"[，,]", short)[0].strip()
            # 只在疑似碎片时重取，避免把本来正确的简称改坏
            if looks_like_short_fragment(short, full):
                repaired = disease_short_from_full(full)
                if repaired:
                    short = repaired
            if short:
                ind["indication_short"] = short

def _collect_new_indication_dates(pdf_bytes: bytes) -> list[dict]:
    """申报材料里「新增适应症/功能主治… | 获批时间」那张表：两套解析互相补漏。"""
    items = list(_extract_new_indication_dates(pdf_bytes) or [])
    known = {(str(x.get("text") or ""), str(x.get("date") or "")) for x in items}
    for extra in extract_approval_dates(pdf_bytes):
        key = (str(extra.get("content") or ""), str(extra.get("date") or ""))
        if key not in known:
            items.append({"text": extra.get("content"), "date": extra.get("date")})
            known.add(key)
    return items


def _pdf_indication_section(pdf_bytes: bytes) -> str:
    """取 PDF「说明书全部适应症/功能主治」那一段，用于识别首次申报时的初始适应症。"""
    try:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
            text = unicodedata.normalize(
                "NFKC", "\n".join(page.get_text() for page in doc)
            )
    except Exception:  # noqa: BLE001
        return ""
    # PDF 表格字段前有时带私有区图标（如“现行医保目录”前的徽标字符），先清掉再匹配
    text = re.sub(r"[\ue000-\uf8ff]", "", text)
    m = re.search(
        r"说明书全部适应症(?:/功能主治)?\s*\n?(.*?)"
        r"(?=\n\s*(?:说明书用法用量|说明书中联合用药|中国大陆首次上市时间|全球首个上市|"
        r"现行医保目录的医保支付范围))",
        text,
        re.S,
    )
    return re.sub(r"\s+", "", m.group(1)) if m else ""


def _initial_indication_date_from_pdf(pdf_bytes: bytes, fallback_date: str = "") -> tuple[str, str]:
    """最早申报年 PDF 的初始适应症段 + 首次上市时间。

    最早申报年的 PDF 可能没有「中国大陆首次上市时间」，此时用最新官方
    PDF/PPT 的药品级首次上市时间兜底；适应症名单仍只取最早申报年的那一段。
    """
    section = _pdf_indication_section(pdf_bytes)
    info = _extract_pdf_key_info(pdf_bytes)
    date = _validate_date(str(info.get("china_approval_date") or "").strip())
    if not date:
        date = _validate_date(str(fallback_date or "").strip())
    return section, date


def _fill_missing_approval_dates(products: list[dict], limit: int = 10) -> None:
    """通用补适应症获批日期：官方公告/企业新闻稿单来源即可，普通媒体仍需双域名。"""
    filled = 0
    search_cache: dict[tuple, dict | None] = {}

    def _search_detail(query, max_results):
        try:
            return ds_search(query, max_results, detail=True)
        except TypeError:
            return ds_search(query, max_results)

    for prod in products:
        if filled >= limit:
            break
        # 百科补出来的原研行：日期不能沿用类似药的，宁可留空
        if prod.get("_from_baike") or prod.get("_from_web"):
            continue
        # 仿制行不重复网搜；参考原研的行在函数末尾从原研已核实日期同步
        if prod.get("origin_type") == "仿制":
            continue
        generic = str(prod.get("generic_name") or "")
        brand = _clean_brand_name(prod.get("brand_name") or "")
        query_name = f"{generic} {brand}".strip()
        china_date = str(prod.get("china_approval_date") or "")
        for ind in prod.get("indications", []):
            if filled >= limit:
                break
            if ind.get("approval_country", "中国") != "中国":
                continue
            # 已有日期但没有来源的也重新核一次（例如旧材料只给了 YYYY-MM）
            if ind.get("approval_date") and ind.get("approval_source"):
                continue
            full = str(ind.get("indication_full") or "")
            # 查获批时间要用**具体病名（分型/全称）**：简称是大类（乳腺癌），
            # 拿「乳腺癌 获批时间」去搜只会搜到一堆无关结果
            short = str(ind.get("indication_subtype") or ind.get("indication_short") or "")
            if len(short) < 2 or not full:
                continue
            cache_key = (query_name, short, full, china_date)
            if cache_key in search_cache:
                got = search_cache[cache_key]
            else:
                got = resolve_indication_approval_date(_search_detail, query_name, full, short, china_date)
                search_cache[cache_key] = got
            if not got:
                continue
            ind["approval_date"] = got["date"]
            ind["approval_source"] = got["source"]
            filled += 1
            logger.info(f"📅 补获批时间: {generic} / {short} -> {got['date']} ({got['source']})")

    # 参考原研的仿制行：同适应症的获批时间可沿用原研已核实日期（data_note 已标参考原研）
    origin_inds = [
        ind
        for prod in products
        if prod.get("origin_type") in ("原研", "改良型新药")
        for ind in (prod.get("indications") or [])
        if ind.get("approval_country", "中国") == "中国" and ind.get("approval_date")
    ]
    if not origin_inds:
        return
    for prod in products:
        if prod.get("origin_type") != "仿制" or "参考原研" not in str(prod.get("data_note") or ""):
            continue
        for ind in prod.get("indications") or []:
            if ind.get("approval_country", "中国") != "中国" or ind.get("approval_date"):
                continue
            full_key = _canonical_indication_full_key(ind)
            short_key = _indication_short_key_for_output(ind)
            for oind in origin_inds:
                if (
                    (full_key and full_key == _canonical_indication_full_key(oind))
                    or (
                        short_key == _indication_short_key_for_output(oind)
                        and str(ind.get("indication_subtype") or "").strip()
                        == str(oind.get("indication_subtype") or "").strip()
                    )
                ):
                    ind["approval_date"] = oind.get("approval_date", "")
                    ind["approval_source"] = oind.get("approval_source", "")
                    break


def _add_recent_indications_from_news(products: list[dict], generic_name: str = "") -> None:
    """搜索媒体报道并交叉核验来源，补充官方申报材料提交后新获批的适应症（通用规则）。"""
    if not products:
        return
    targets = [
        prod for prod in products
        if prod.get("origin_type") in ("原研", "改良型新药")
    ] or products[:1]
    for prod in targets:
        brand = _clean_brand_name(prod.get("brand_name") or "")
        generic = str(prod.get("generic_name") or generic_name or "").strip()
        if not generic and not brand:
            continue
        label = f"{brand}（通用名：{generic}）" if brand else generic
        # 只保留最核心的一路查询；商品名为空时退回通用名，避免搜成泛词。
        search_name = brand or generic
        queries = [f"{search_name} 最新获批适应症".strip()] if search_name else []
        hits: list[dict] = []
        seen_urls: set[str] = set()
        for query in dict.fromkeys(q for q in queries if q):
            try:
                res = ds_search(query, 8, detail=True)
            except TypeError:
                try:
                    res = ds_search(query, 8)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("🆕 [最新获批新闻] %s 搜索失败: %s", generic, exc)
                    res = []
            except Exception as exc:  # noqa: BLE001
                logger.warning("🆕 [最新获批新闻] %s 搜索失败: %s", generic, exc)
                res = []
            for hit in res or []:
                if not isinstance(hit, dict):
                    continue
                url = str(hit.get("url") or "").strip()
                if not url or url in seen_urls:
                    continue
                seen_urls.add(url)
                hits.append(hit)
        if not hits:
            logger.info("🆕 [最新获批新闻] %s 未搜索到相关资料", generic)
            continue
        logger.info("🆕 [最新获批新闻] %s 命中 %d 条资料，开始提取", generic, len(hits))
        existing = list(prod.get("indications") or [])
        existing_names: list[str] = []
        for ind in existing:
            full = str(ind.get("indication_full") or "")
            subtype = str(ind.get("indication_subtype") or "").strip()
            age = next(
                (word for word in indication_llm.AGE_MARKERS if word in full or word in subtype),
                "",
            )
            existing_label = f"{ind.get('indication_short') or ''}/{subtype}".strip("/")
            if age:
                existing_label += f"[{age}]"
            if existing_label and existing_label not in existing_names:
                existing_names.append(existing_label)
        existing_hint = "、".join(existing_names[:30]) or "无"
        def _hit_score(hit: dict) -> int:
            title = str(hit.get("title") or "")
            body = str(hit.get("summary") or hit.get("content") or hit.get("snippet") or "")
            text = f"{title} {body}"
            score = 0
            if re.search(r"获批|批准|新适应症|新增适应症|获批上市", title):
                score += 10
            if re.search(r"新适应症|新增适应症|获批上市|获批新", text):
                score += 3
            if "医保" in title and "获批" not in title:
                score -= 5
            if "faqd" in str(hit.get("url") or ""):
                score -= 3
            return score

        hit_lines = []
        for idx, hit in enumerate(sorted(hits, key=_hit_score, reverse=True)[:18], 1):
            title = str(hit.get("title") or "").strip()
            content = str(
                hit.get("summary") or hit.get("content") or hit.get("snippet") or ""
            )
            content = re.sub(r"\s+", " ", content)[:700]
            hit_lines.append(
                f"[{idx}] 标题：{title}\n网址：{hit.get('url') or ''}\n摘要：{content}"
            )
        prompt = f"""请从以下资料中逐条列出【{label}】在中国已获批、但不在已有列表中的适应症（包括申报材料提交后新获批/新增的）。
严格输出JSON：{{"indications":[{{"indication_short":"极简病名","indication_full":"完整描述（保留原文人群/年龄限定）","population":"成人/青少年/儿童等，原文没有就留空","approval_date":"资料明确写出的获批日期 YYYY-MM-DD 或 YYYY-MM，没写就留空","source_url":"上述资料中支持本条的一条真实网址"}}]}}
【死命令】
1. 只提取资料中明确属于本药的、尚未在已有列表中的新获批/新增适应症；即标题/摘要明确写“获批上市/获批新适应症/新增第X项适应症”的，必须逐条提取，不要因为已有列表里有同类疾病就省略。
2. 已有适应症不要重复输出：{existing_hint}。
3. 同疾病但人群/年龄不同（如已有[成人]、新出现[青少年]或[儿童]）不算重复，必须单独输出。
4. indication_full 必须保留原文的人群/年龄和限定条件；成人、青少年、儿童等不同获批适应症必须分别输出，不得合并成同名。
5. source_url 必须从上述资料网址中选择真实存在的一条；找不到资料来源就不要输出这条。
6. approval_date 只写摘要/正文里明确写出的获批日期，不得用网页元数据日期或药品上市/首次上市日期代替；资料没说就留空。
7. 找不到就返回 "indications": []；不要编造。
资料：
{chr(10).join(hit_lines)}"""
        result = _call_llm(prompt, WebPatchResult, stage="web")
        items = getattr(result, "indications", None) or []
        if not items:
            logger.info("🆕 [最新获批新闻] %s 模型未提取到新增适应症 result=%s",
                        generic, result.model_dump_json() if result else None)
        added = 0

        def _item_field(item, key):
            if isinstance(item, dict):
                return item.get(key, "")
            return getattr(item, key, "")

        for item in items:
            raw_short = str(_item_field(item, "indication_short") or "").strip()
            raw_full = str(_item_field(item, "indication_full") or raw_short).strip()
            population = str(_item_field(item, "population") or "").strip()
            if population and population not in raw_full:
                raw_full = f"{raw_full}（{population}）"
            if not raw_short and not raw_full:
                continue
            short_clean = _clean_disease_name(raw_short or raw_full[:20])
            short = _normalize_disease_with_dict(short_clean) or short_clean
            full = _clean_indication_text(raw_full or short)
            if not short or not full:
                continue
            new_ages = [word for word in indication_llm.AGE_MARKERS if word in full]
            skip = False
            for ex in existing:
                ex_full = str(ex.get("indication_full") or "")
                ex_sub = str(ex.get("indication_subtype") or "").strip()
                ex_short = (
                    _normalize_disease_with_dict(str(ex.get("indication_short") or ""))
                    or str(ex.get("indication_short") or "")
                )
                ex_ages = [
                    word for word in indication_llm.AGE_MARKERS
                    if word in ex_full or word in ex_sub
                ]
                age_diff = bool(new_ages) and not any(age in ex_ages for age in new_ages)
                if not age_diff and (
                    short == ex_short
                    or (ex_sub and (ex_sub == short or ex_sub in full))
                    or (
                        full
                        and _indication_full_key_for_output({"indication_full": full})
                        == _indication_full_key_for_output({"indication_full": ex_full})
                    )
                ):
                    skip = True
                    break
            if skip:
                continue
            source_url = str(_item_field(item, "source_url") or "").strip()
            if source_url not in seen_urls:
                source_url = ""
                short_tokens = [tok for tok in (short, _clean_disease_name(raw_short)) if tok]
                for hit in hits:
                    text = " ".join(str(hit.get(key) or "") for key in ("title", "content", "summary", "snippet"))
                    if any(tok in text for tok in short_tokens):
                        source_url = str(hit.get("url") or "").strip()
                        break
            if not source_url and len(hits) == 1:
                source_url = str(hits[0].get("url") or "").strip()
            if not source_url:
                continue
            got_date = resolve_from_hits(
                hits, short, full, str(prod.get("china_approval_date") or "")
            )
            new_ind = {
                "indication_short": short,
                "indication_full": full,
                "approval_country": "中国",
                # 日期只取同一批新闻资料里经证据句校验的结果（双域名或官方来源）
                "approval_date": got_date["date"] if got_date else "",
                "approval_source": got_date["source"] if got_date else "",
                "guidelines": [],
                "_web_new": True,
                "_web_news_source": source_url,
            }
            prod.setdefault("indications", []).append(new_ind)
            existing.append(new_ind)
            added += 1
        if added:
            logger.info("🆕 [最新获批新闻] %s 补充 %d 条适应症", generic, added)


def _fill_product_info_from_baike(products: list[dict]) -> None:
    """所有网搜的第一步：先查百度百科补「上市时间 / 厂家」，查不到再走搜索。

    只补空值，绝不覆盖已有值；百科没有的字段一律留空。
    """
    for prod in products:
        brand = str(prod.get("brand_name") or "").strip()
        if not brand or len(brand) < 2:
            continue
        need_date = not str(prod.get("china_approval_date") or "").strip()
        if not (need_date or not str(prod.get("manufacturer") or "").strip()):
            continue
        info = baike_source.fetch_drug(brand)
        if not info:
            continue
        if need_date and info.get("china_approval_date"):
            prod["china_approval_date"] = info["china_approval_date"]
            logger.info("🧭 [百科] 补上市时间: %s / %s -> %s",
                        prod.get("generic_name"), brand, info["china_approval_date"])
        if not prod.get("manufacturer") and info.get("manufacturer"):
            prod["manufacturer"] = info["manufacturer"]


def _fill_brand_from_metadata(products: list[dict]) -> None:
    """解析后第一步：用通用名+厂家+上市时间找本品商品名；只填空，且只接受唯一品牌。"""
    filled = 0
    for prod in products:
        if filled >= 8:
            break
        if str(prod.get("brand_name", "")).strip():
            continue
        generic = str(prod.get("generic_name", "")).strip()
        mfr = normalize_manufacturer(prod.get("manufacturer", ""))
        if not generic or not mfr:
            continue
        date = str(prod.get("china_approval_date", "") or "")
        query = f"{generic} {mfr} {date} 中文商品名 获批上市".replace("  ", " ").strip()
        hits = ds_search(query, 5)
        if not hits:
            continue
        prompt = f"""从资料中找出这个药品的商品名。严格输出 JSON：
{{"brand_names":["商品名"],"manufacturer":"厂家","evidence":"原文依据"}}
只输出资料中明确出现的中文商品名；不要输出英文商品名；可能对应多个商品名时全部列出；不确定就返回空数组。
通用名：{generic}
厂家：{mfr}
上市时间：{date}
资料：{hits}"""
        result = _call_llm(prompt, BrandFromMetaResult, stage="brand")
        if not result:
            continue
        brands = []
        for raw in result.brand_names or []:
            brand = _clean_brand_name(raw)
            if brand and _is_chinese_brand(brand) and brand not in brands:
                brands.append(brand)
        if len(brands) != 1:
            logger.info(f"🌐 本品商品名不唯一，留空: {generic} {brands}")
            continue
        search_mfr = normalize_manufacturer(result.manufacturer or "")
        if search_mfr and mfr not in search_mfr and search_mfr not in mfr:
            logger.info(f"🌐 本品商品名厂家不匹配，跳过: {generic} {brands[0]} {search_mfr} != {mfr}")
            continue
        if _brand_is_manufacturer_like(brands[0], mfr):
            logger.info(f"🌐 本品商品名像厂家名，跳过: {generic} {brands[0]}")
            continue
        if not _brand_matches_generic(generic, brands[0]):
            continue
        prod["brand_name"] = brands[0]
        filled += 1
        logger.info(f"🌐 本品商品名: {generic} / {mfr} -> {brands[0]}")


def _enrich_missing_dosage(products: list[dict]) -> None:
    """只补空 dosage_full；不覆盖已有用法用量。"""
    filled = 0
    for prod in products:
        if filled >= 12:
            break
        if prod.get("_from_web"):
            continue
        generic = str(prod.get("generic_name", "")).strip()
        brand = _clean_brand_name(prod.get("brand_name", ""))
        if not generic:
            continue
        for ind in prod.get("indications", []):
            if filled >= 12:
                break
            if str(ind.get("dosage_full") or ind.get("dosage") or "").strip() not in ("", "未提供", "未提及", "未知", "暂无"):
                continue
            short = str(ind.get("indication_short", "")).strip()
            if not short:
                continue
            hits = ds_search(f"{generic} {brand} {short} 用法用量 说明书", 3)
            if not hits:
                continue
            prompt = f"""只提取下面资料中【{generic}】针对【{short}】的用法用量原文。
严格输出 JSON：{{"dosage_full":"完整用法用量"}}
资料没有明确用法用量就返回空字符串，不要编。
资料：{hits}"""
            result = _call_llm(prompt, DosageTextResult, stage="dosage")
            dosage = str(result.dosage_full or "").strip() if result else ""
            if dosage and dosage not in {"未提供", "未提及", "未知", "暂无"}:
                ind["dosage_full"] = dosage
                filled += 1
                logger.info(f"🌐 补用法用量: {generic} / {short}")


def _enrich_missing_brands(products: list[dict]) -> None:
    """最后一个网搜步骤：只补缺失商品名；厂家不同时新增产品，不污染原行。"""
    existing_keys = {
        (
            str(prod.get("generic_name", "")).strip(),
            str(prod.get("brand_name", "")).strip(),
            normalize_manufacturer(prod.get("manufacturer", "")),
        )
        for prod in products
    }
    existing_brand_keys = {
        (str(prod.get("generic_name", "")).strip(), str(prod.get("brand_name", "")).strip())
        for prod in products
        if str(prod.get("brand_name", "")).strip()
    }
    additions: list[dict] = []
    addition_by_key: dict[tuple, dict] = {}
    enriched = 0

    for prod in list(products):
        if enriched >= 8:
            break
        generic = str(prod.get("generic_name", "")).strip()
        inds = prod.get("indications", [])
        missing = [
            ind for ind in inds
            if not _clean_brand_name(ind.get("brand_name", ""))
        ]
        if not generic or not missing:
            continue

        indication_lines = "\n".join(
            f"- {ind.get('indication_short', '')}" for ind in missing[:12]
        )
        hits = ds_search(f"{generic} 商品名 适应症 厂家 获批 上市", 5)
        if not hits:
            continue
        prompt = f"""你是药品数据核对员。根据资料，为下列通用名的适应症匹配商品名和厂家。
只提取资料中明确出现的对应关系；不确定的留空，不要猜。
注意同一通用名在不同适应症下可能有不同商品名；优先中文商品名。
英文别名：Wegovy=诺和盈，Ozempic=诺和泰，Rybelsus=诺和忻。
通用名：{generic}
适应症：
{indication_lines}
输出 JSON：
{{"indications":[{{"indication_short":"适应症名","brand_name":"商品名","manufacturer":"厂家"}}]}}
资料：{hits}"""
        result = _call_llm(prompt, BrandByIndicationResult, stage="brand")
        if not result:
            continue

        product_mfr = normalize_manufacturer(prod.get("manufacturer", ""))
        for item in result.indications:
            brand = _clean_brand_name(item.brand_name or "")
            if not brand or not _is_chinese_brand(brand) or not _is_plausible_brand(brand):
                continue
            if not _brand_matches_generic(generic, brand):
                continue
            search_mfr = normalize_manufacturer(item.manufacturer or "")
            # 商品名和厂家必须出自同一段资料，否则就是张冠李戴
            if search_mfr and not _hits_pair(hits, brand, search_mfr):
                logger.info("🌐 商品名/厂家没有同段依据，跳过: %s / %s / %s", generic, brand, search_mfr)
                continue
            target = _normalize_disease_with_dict(item.indication_short or "")
            matched_ind = None
            for ind in missing:
                ind_norm = _normalize_disease_with_dict(ind.get("indication_short", ""))
                if target and ind_norm and (target == ind_norm or target in ind_norm or ind_norm in target):
                    matched_ind = ind
                    break
            if matched_ind is None:
                continue

            # PDF/申报材料的企业名称是权威的；厂家不一致先看是不是授权企业
            if product_mfr and search_mfr and search_mfr not in product_mfr and product_mfr not in search_mfr:
                # 厂家对不上就不再往原行上贴商品名：汉奈佳（复宏汉霖）被贴到皮尔法伯
                # 那行过（原研贺俪安），出来就是「汉奈佳 | 皮尔法伯 | 国产」这种笑话
                key = (generic, brand, search_mfr)
                new_ind = dict(matched_ind)
                new_ind["brand_name"] = brand
                if key in addition_by_key:
                    addition_by_key[key]["indications"].append(new_ind)
                    continue
                # 同一商品名已经存在：这是厂家/MAH 口径冲突，不要新增一个“仿制”行
                if (generic, brand) in existing_brand_keys:
                    continue
                if key in existing_keys:
                    continue
                new_prod = {
                    "generic_name": generic,
                    "brand_name": brand,
                    "manufacturer": search_mfr,
                    "origin_type": "仿制" if prod.get("origin_type") == "原研" else "",
                    "china_approval_date": prod.get("china_approval_date", ""),
                    "dosage_form": prod.get("dosage_form", ""),
                    "specification": prod.get("specification", ""),
                    "indications": [new_ind],
                    # 网搜新增的品牌不继承官方文件 URL，避免冒充官方产品绕过去重
                    "nhsa_pdf_url": "",
                    "nhsa_ppt_url": "",
                }
                additions.append(new_prod)
                addition_by_key[key] = new_prod
                existing_keys.add(key)
                logger.info(f"🌐 商品名新增产品: {generic} / {brand} / {search_mfr}")
                continue

            # 厂家未知时，不能把商品名硬塞给已有厂家，跳过
            if not search_mfr and product_mfr:
                continue

            matched_ind["brand_name"] = brand
            if search_mfr and not product_mfr:
                prod["manufacturer"] = search_mfr

        brands = {ind.get("brand_name") for ind in inds if ind.get("brand_name")}
        if not prod.get("brand_name") and len(brands) == 1:
            prod["brand_name"] = next(iter(brands))
        enriched += 1
        logger.info(f"🌐 商品名补全: {generic} -> {sorted(brands)}")

    products.extend(additions)


def _short_from_indication_text(text: str) -> str:
    """从适应症原文里抠一个病名，给前端做简称用（后续还会经 _split_short_subtype 归一）。"""
    m = re.search(
        r"[\u4e00-\u9fa5A-Za-z0-9\-]{2,20}(?:癌|淋巴瘤|白血病|骨髓瘤|肉瘤|荨麻疹|关节炎|哮喘|皮炎|病)",
        str(text or ""),
    )
    return (m.group(0) if m else str(text or "")[:20]).strip()[:40]


def _infer_origin_types(products: list[dict]) -> None:
    """补「原研/仿制」判断（很多行这里是空的）。

    规则：
      1. 厂家命中原研厂家字典（罗氏、艾伯维…）→ 原研
      2. 同通用名下已有原研 → 其余无标记的一律仿制
      3. 仍判不出 → 留空，不猜
    """
    for prod in products:
        if prod.get("origin_type"):
            continue
        mfr = str(prod.get("manufacturer") or "").strip().lower()
        if not mfr:
            continue
        for alias, standard_name in ORIGIN_MFR_MAPPING.items():
            if alias and alias in mfr:
                prod["origin_type"] = "原研"
                prod["manufacturer"] = prod.get("manufacturer") or standard_name
                break

    if any(str(p.get("origin_type")) == "原研" for p in products):
        for prod in products:
            if not prod.get("origin_type"):
                prod["origin_type"] = "仿制"


def _nmpa_origin_company(nmpa: dict) -> str:
    """原研行厂家取生产单位；生产单位缺失时才退回上市许可持有人。"""
    manufacturer = normalize_manufacturer(str((nmpa or {}).get("manufacturer") or ""))
    if manufacturer:
        return manufacturer
    return normalize_manufacturer(str((nmpa or {}).get("holder") or ""))


def _nmpa_origin_manufacturer(generic_name: str) -> str:
    """NMPA 原研：境外优先；无境外时用境内最早产品（排除改良型新药/仿制）。"""
    name = str(generic_name or "").strip()
    if not name:
        return ""
    try:
        hit = nmpa_source.lookup(name) or {}
    except nmpa_source.NmpaError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("🏛️ [NMPA原研判断] %s 查询失败: %s", name, exc)
        return ""
    if not hit.get("found"):
        return ""
    scope = str(hit.get("scope") or "")
    if scope == "境外生产药品":
        return _nmpa_origin_company(hit)
    if scope != "境内生产药品":
        return ""
    reg_type = _judge_origin_by_reg(str(hit.get("reg_category") or ""))
    if reg_type in ("改良型新药", "仿制"):
        return ""
    return _nmpa_origin_company(hit)


def _apply_nmpa_origin_preliminary(products: list[dict], generic_name: str) -> None:
    """只补没有注册分类判断结果的行；PDF/PPT 注册分类已经定下来的不覆盖。"""
    blanks = [
        p for p in products
        if not str(p.get("origin_type") or "").strip()
        and str(p.get("manufacturer") or "").strip()
    ]
    if not blanks:
        return
    origin_mfr = _nmpa_origin_manufacturer(generic_name)
    if not origin_mfr:
        return
    for prod in blanks:
        mfr = normalize_manufacturer(str(prod.get("manufacturer") or ""))
        if not mfr:
            continue
        if mfr == origin_mfr or mfr in origin_mfr or origin_mfr in mfr:
            prod["origin_type"] = "原研"
        else:
            prod["origin_type"] = "仿制"


def _add_nmpa_originator(products: list[dict], drug_name: str, nmpa: dict | None = None) -> None:
    """新药线第一步先建 NMPA 原研行。

    后续 PDF/PPT 若是同一个药就合并进这行，若是其他剂型/厂家再新建行。
    """
    if nmpa is None:
        nmpa, _ = _lookup_nmpa(drug_name)
    if not nmpa.get("found"):
        return
    scope = str(nmpa.get("scope") or "")
    reg_type = _judge_origin_by_reg(str(nmpa.get("reg_category") or ""))
    if scope == "境外生产药品":
        origin_type = "原研"
    elif scope == "境内生产药品" and reg_type not in ("改良型新药", "仿制"):
        origin_type = "原研"
    else:
        return

    manufacturer = _nmpa_origin_company(nmpa)
    if not manufacturer:
        return
    raw_form = str(nmpa.get("dosage_form") or "").strip()
    if "原料药" in raw_form:
        return
    dosage_form = _normalize_dosage_form(raw_form) if raw_form else ""
    product_name = str(nmpa.get("product_name") or "").strip() or drug_name
    brand = _clean_brand_name(str(nmpa.get("brand_name") or ""))

    for prod in products:
        if not _same_generic(str(prod.get("generic_name") or ""), product_name):
            continue
        if normalize_manufacturer(str(prod.get("manufacturer") or "")) != manufacturer:
            continue
        existing_form = str(prod.get("dosage_form") or "").strip()
        existing_form = _normalize_dosage_form(existing_form) if existing_form else ""
        if dosage_form and existing_form and existing_form != dosage_form:
            continue
        if not prod.get("origin_type"):
            prod["origin_type"] = origin_type
        if not prod.get("brand_name") and brand:
            prod["brand_name"] = brand
        if not prod.get("_nmpa_reg_no"):
            prod["_nmpa_reg_no"] = str(nmpa.get("reg_no") or "")
        return

    year = nmpa_source._reg_year(str(nmpa.get("reg_no") or ""))
    approved = _validate_date(str(nmpa.get("approved_date") or ""))
    date = approved
    if approved and year:
        m_year = re.match(r"(\d{4})", approved)
        if m_year and int(m_year.group(1)) > year:
            # NMPA 的「批准日期」是换证/发证日期，不能当首次批准时间
            date = f"{year}年"
    elif not approved:
        date = f"{year}年" if year else ""
    products.append({
        "generic_name": product_name,
        "brand_name": brand,
        "manufacturer": manufacturer,
        "origin_type": origin_type,
        "origin_region": "进口" if scope == "境外生产药品" else "国产",
        "price_market": "",
        "china_approval_date": date,
        "dosage_form": dosage_form,
        "specification": str(nmpa.get("specification") or ""),
        "indications": [],
        "nhsa_pdf_url": "",
        "nhsa_ppt_url": "",
        "_from_nmpa": True,
        "_nmpa_reg_no": str(nmpa.get("reg_no") or ""),
    })
    logger.info("🏛️ [NMPA] 补建原研行: %s / %s / %s（%s）",
                product_name, brand, manufacturer, date or "年份未知")


def _merge_pdf_into_originator(products: list[dict], prod: dict) -> bool:
    """PDF/PPT 产品如果就是 NMPA 原研，合并进原研行，不另起一行。"""
    if str(prod.get("origin_type") or "") == "改良型新药":
        return False
    mfr = normalize_manufacturer(str(prod.get("manufacturer") or ""))
    raw_form = str(prod.get("dosage_form") or "").strip()
    form = _normalize_dosage_form(raw_form) if raw_form else ""
    for idx, base in enumerate(products):
        if str(base.get("origin_type") or "") != "原研":
            continue
        if not _same_generic(
            str(base.get("generic_name") or ""), str(prod.get("generic_name") or "")
        ):
            continue
        base_mfr = normalize_manufacturer(str(base.get("manufacturer") or ""))
        if mfr and base_mfr and mfr != base_mfr:
            if mfr not in base_mfr and base_mfr not in mfr:
                continue
        base_form = str(base.get("dosage_form") or "").strip()
        base_form = _normalize_dosage_form(base_form) if base_form else ""
        if form and base_form and form != base_form:
            continue
        merged = dict(prod)
        for key in (
            "brand_name", "manufacturer", "dosage_form", "specification",
            "china_approval_date", "origin_region", "data_note",
        ):
            if not str(merged.get(key) or "").strip() and base.get(key):
                merged[key] = base[key]
        merged["origin_type"] = "原研"
        if not merged.get("nhsa_pdf_url"):
            merged["nhsa_pdf_url"] = base.get("nhsa_pdf_url", "")
        if not merged.get("nhsa_ppt_url"):
            merged["nhsa_ppt_url"] = base.get("nhsa_ppt_url", "")
        if base.get("_from_nmpa"):
            merged["_from_nmpa"] = True
        products[idx] = merged
        return True
    return False


def _build_originator_from_baike(products: list[dict], generic_name: str) -> None:
    """缺原研时，用「参照药名」查百科补一条原研行。

    只处理「有类似药、但没有原研行」这一种情况：
      - 品牌/厂家/规格/国内获批时间从百科取，取不到就留空（不猜）；
      - 适应症从已有的类似药行复制，但清空获批时间（原研的日期不能沿用类似药）。
    「整个药一行都没有」的情况不在这里处理（需要另外决定行粒度）。
    """
    if not products:
        return
    if any(str(p.get("origin_type") or "") == "原研" for p in products):
        return

    queries: list[str] = []
    for p in products:
        ref = str(p.get("_reference_brand") or "").strip()
        if ref and ref not in queries:
            queries.append(ref)

    # 申报材料里没写参照药时，用已有品牌反查百科（条目常写「为原研药X的生物类似药」）
    if not queries:
        for p in products[:3]:
            brand = str(p.get("brand_name") or "").strip()
            if not brand:
                continue
            info = baike_source.fetch_drug(brand)
            if info and info.get("reference_brand"):
                queries.append(str(info["reference_brand"]))
                break

    if not queries:
        logger.info("🧭 [百科] %s 没找到参照药，跳过原研补建", generic_name)
        return

    existing = {
        (str(p.get("generic_name") or "").strip(), str(p.get("brand_name") or "").strip())
        for p in products
    }
    src = products[0]

    for query in queries:
        info = baike_source.fetch_drug(query)
        if not info:
            continue
        # 防串药：参照药必须是同一个通用名。
        # 例：汉利康的 PPT 里「参照药品建议：托珠单抗」是类风湿关节炎那一条的参照药，
        # 拿它当利妥昔单抗的原研就会造出个完全无关的产品。
        haystack = f"{info.get('title','')}{info.get('summary','')}"
        if generic_name and generic_name not in haystack and generic_name.replace("注射液", "") not in haystack:
            logger.info("🧭 [百科] 参照药 %s 不属于 %s，跳过", query, generic_name)
            continue
        brand = str(info.get("brand_cn") or query).strip()
        if not brand or (generic_name, brand) in existing:
            continue

        manufacturer = str(info.get("manufacturer") or "").strip()
        origin_region = ""
        if manufacturer:
            low = manufacturer.lower()
            for alias, _std in ORIGIN_MFR_MAPPING.items():
                if alias in low:
                    origin_region = "进口"
                    break

        indications = []
        for text in info.get("indications") or []:
            text = str(text).strip()
            if not text:
                continue
            indications.append({
                "indication_short": _short_from_indication_text(text),
                "indication_full": text,
                "approval_country": "中国",
                # 百科不给"这一条适应症的获批时间"，留空，不沿用类似药的
                "approval_date": "",
                "guidelines": [],
            })
        if not indications:
            # 百科没给适应症时，才退回从类似药复制（同样清空日期）
            for ind in src.get("indications") or []:
                if not ind.get("indication_short") and not ind.get("indication_full"):
                    continue
                copied = dict(ind)
                copied["brand_name"] = brand
                copied["approval_date"] = ""
                copied["indication_approval_source"] = ""
                indications.append(copied)
        if not indications:
            continue

        products.append({
            "generic_name": generic_name or src.get("generic_name", ""),
            "brand_name": brand,
            "manufacturer": manufacturer,
            "origin_type": "原研",
            "origin_region": origin_region,
            "price_market": "",
            "china_approval_date": str(info.get("china_approval_date") or ""),
            "dosage_form": src.get("dosage_form") or "",
            "specification": str(info.get("spec") or ""),
            "indications": indications,
            # 百科不是官方申报材料，不继承 NHSA 链接，避免冒充官方产品
            "nhsa_pdf_url": "",
            "nhsa_ppt_url": "",
            "_from_baike": True,
            "_source_url": str(info.get("source_url") or ""),
        })
        logger.info("🧭 [百科] 补建原研: %s / %s / 厂家=%s / 国内获批=%s / 来源=%s",
                    generic_name, brand, manufacturer or "-",
                    info.get("china_approval_date") or "-", info.get("source_url"))
        return

    logger.info("🧭 [百科] %s 参照药 %s 未命中，未补原研", generic_name, queries)


# ================= 主流程 =================
_GUIDE_DISEASE_HINTS = (
    "非小细胞肺癌", "小细胞肺癌", "霍奇金", "尿路上皮", "肝细胞癌", "食管", "鼻咽",
    "胃", "微卫星", "宫颈", "乳腺", "结直肠", "黑色素瘤", "头颈", "卵巢", "胰腺",
    "前列腺", "肾细胞", "甲状腺", "骨髓瘤", "白血病", "肉瘤", "间皮瘤", "胆道",
    "特应性皮炎", "结节性痒疹", "慢性阻塞性肺疾病", "鼻窦炎", "荨麻疹",
    "嗜酸性食管炎", "大疱性类天疱疮", "重症肌无力", "视神经脊髓炎", "IgG4",
    "银屑病", "克罗恩", "溃疡性结肠炎", "哮喘",
)
_GUIDE_LINE_HINTS = ("围术期", "新辅助", "辅助治疗", "一线", "二线", "三线")


def _disease_covered(name: str, rows: list[dict]) -> bool:
    """这个病名是否已经被某条完整适应症覆盖（含常见同义写法）。"""
    name = str(name or "").strip()
    if not name:
        return False
    variants = {name}
    if INDICATION_DICTS:
        variants.update(DISEASE_VARIANTS.get(name, ()))
        for key in _GUIDE_DISEASE_HINTS:
            if _disease_mentioned(name, key):
                variants.add(key)
    for row in rows:
        text = str(row.get("indication_full") or "") + str(row.get("indication_short") or "")
        if any(v and _disease_mentioned(text, v) for v in variants):
            return True
    return False


def _disease_canonical_keys(text: str) -> set[str]:
    """从适应症文本里抽出可比较的规范病名（用 medical_aliases 的别名）。"""
    value = str(text or "")
    if not value:
        return set()
    keys: set[str] = set()
    for canonical, aliases in DISEASE_ALIASES.items():
        if canonical in value or any(alias and alias in value for alias in aliases):
            keys.add(canonical)
    return keys


def _expand_disease_abbr(text: str) -> str:
    """缩写展开表来自 medical_aliases.json 的 abbreviations 字段，不在代码里另建字典。"""
    if not INDICATION_DICTS:
        return str(text or "")
    for short, full in ABBREVIATIONS.items():
        text = text.replace(short, full)
    return text


def _disease_mentioned(text: str, key: str) -> bool:
    """判断病名是否出现；“小细胞肺癌”不能命中“非小细胞肺癌”里的子串。"""
    text = _expand_disease_abbr(str(text or ""))
    key = _expand_disease_abbr(str(key or ""))
    if not text or not key:
        return False
    if key == "小细胞肺癌":
        return "小细胞肺癌" in text.replace("非小细胞肺癌", "")
    return key in text


def _disease_mentioned_for_date(text: str, name: str) -> bool:
    """获批日期回填用：INDICATION_DICTS=off 时也展开常见缩写。

    生产环境关闭病名字典归一，但 PDF 里的“慢性阻塞性肺疾病（COPD）”仍要能
    匹配 VLM 原始简称“慢阻肺”，否则会漏掉 PDF 表格里的获批时间。
    """
    if _disease_mentioned(text, name):
        return True
    expanded_text = str(text or "")
    expanded_name = str(name or "")
    for short, full in ABBREVIATIONS.items():
        expanded_text = expanded_text.replace(short, full)
        expanded_name = expanded_name.replace(short, full)
    return _disease_mentioned(expanded_text, expanded_name)


def _date_match_key(value: str) -> str:
    """日期表文本/适应症全文做比较前的统一清洗。"""
    text = str(value or "")
    text = re.sub(
        r"^(?:【\d+】|\[\d+\]|[（(]?\d{1,2}\s*[)）.、:：]|[①②③④⑤⑥⑦⑧⑨⑩])\s*",
        "",
        text,
    )
    text = re.sub(r"[\s（）()：:，,。.；;、·]+", "", text)
    return re.sub(r"^(?:本品)?(?:适用于|用于)", "", text)


def _indication_text_matches_date(text: str, ind: dict) -> bool:
    """用适应症全文匹配日期表文本。

    不能用简称直接匹配：PDF 里的背景段落也可能顺带提到 COPD/哮喘，
    会把“注册证书到期时间”等日期误当成该适应症的获批时间。
    """
    full = _date_match_key(ind.get("indication_full") or "")
    item = _date_match_key(text)
    if full and item and len(full) >= 8 and len(item) >= 8:
        return full in item or item in full
    short = str(ind.get("indication_short") or "")
    return bool(short and _disease_mentioned_for_date(text, short))


def _orig_matches_row(orig: dict, full: str) -> bool:
    short = str(orig.get("indication_short") or "").strip()
    if short and _disease_mentioned(full, short):
        return True
    if not INDICATION_DICTS:
        return False
    gtext = " ".join(str(g.get("name", "")) for g in (orig.get("guidelines") or []))
    for key in _GUIDE_DISEASE_HINTS:
        if _disease_mentioned(gtext, key) and _disease_mentioned(full, key):
            return True
    return False


def _pick_guidelines(guidelines, full: str, orig_short: str) -> list[dict]:
    """把一条适应症 blob 里的指南逐条过滤到具体适应症行。

    - 指南名里的病名对不上原文：丢掉
    - 推荐里的病名对不上原文：只保留指南名（推荐清空）
    - 推荐写了治疗线（围术期/新辅助/一线…）而原文没有：推荐清空
    - 指南名和推荐都没有病名：只在这条原始适应症的简称能命中原文时继承
    """
    # 注意：INDICATION_DICTS=off 时以前直接 return []，导致指南全部丢失。
    # 关掉字典只是不再用 hints 规则，仍然应该按「病名是否出现在原文里」挂指南。
    use_hints = bool(INDICATION_DICTS)
    picked = []
    for guide in guidelines or []:
        name = str(guide.get("name") or "").strip()
        rec = str(guide.get("recommendation") or "").strip()
        if not name and not rec:
            continue
        name_hits = [k for k in _GUIDE_DISEASE_HINTS if _disease_mentioned(name, k)] if use_hints else []
        rec_hits = [k for k in _GUIDE_DISEASE_HINTS if _disease_mentioned(rec, k)] if use_hints else []
        if name_hits and not any(_disease_mentioned(full, k) for k in name_hits):
            continue
        if rec_hits and not any(_disease_mentioned(full, k) for k in rec_hits):
            if not name_hits:
                continue
            rec = ""
        line_hits = [w for w in _GUIDE_LINE_HINTS if w in rec]
        if line_hits:
            rec = _filter_recommendation(rec, full)
        if not name_hits and not rec_hits and not (
            orig_short and (_disease_mentioned(full, orig_short) or _disease_overlap(orig_short, full))
        ):
            continue
        if not name_hits and not rec_hits and not rec:
            rec = ""
        picked.append({"name": name, "recommendation": rec})
    return picked


def _filter_recommendation(rec: str, full: str) -> str:
    """按治疗线拆分推荐，只保留与当前适应症原文匹配的段落。"""
    if not rec:
        return rec
    parts = [p.strip() for p in re.split(r"[；;]", rec) if p.strip()]
    if not parts:
        return rec
    kept = []
    for part in parts:
        line_hits = [w for w in _GUIDE_LINE_HINTS if w in part]
        if not line_hits:
            kept.append(part)
            continue
        if any(w in full for w in line_hits):
            kept.append(part)
            continue
        # 原文写“既往治疗失败”时，允许挂“二线”推荐
        if "二线" in line_hits and "既往" in full:
            kept.append(part)
    return "；".join(kept)


def _merge_guidelines(items: list[dict]) -> list[dict]:
    """同名指南合并成一条，避免表格里出现“同一条指南 / 同一条指南”。"""
    order, by_name = [], {}
    for item in items:
        name = item.get("name", "")
        if name not in by_name:
            by_name[name] = []
            order.append(name)
        rec = item.get("recommendation", "")
        if rec and rec not in by_name[name]:
            by_name[name].append(rec)
    merged = []
    for name in order:
        recs = by_name[name]
        merged.append({"name": name, "recommendation": " / ".join(recs)})
    return merged


def _inherit_pdf_indication_fields(regex_inds: list[dict], original: list[dict]) -> None:
    for row in regex_inds:
        full = str(row.get("indication_full", ""))
        row_short = str(row.get("indication_short") or "")
        collected = []
        for orig in original or []:
            orig_short = str(orig.get("indication_short") or "").strip()
            guides = orig.get("guidelines") or []
            # 指南自带病名时，必须和这一行的病名对得上，否则会把 CLL 的指南挂到滤泡性淋巴瘤上
            if guides and any(g.get("indication_short") for g in guides):
                guides = [
                    g for g in guides
                    if _disease_overlap(str(g.get("indication_short") or ""), row_short)
                ]
            collected.extend(_pick_guidelines(guides, full, orig_short))
            if _orig_matches_row(orig, full):
                for key in ("dosage_full", "specification"):
                    if orig.get(key) and not row.get(key):
                        row[key] = orig[key]
        merged = _merge_guidelines(collected)
        if merged and not row.get("guidelines"):
            row["guidelines"] = merged


def _disease_overlap(guide_name: str, text: str) -> bool:
    """指南病名与适应症原文的宽松匹配。

    指南常写「滤泡性淋巴瘤」，而适应症原文是「滤泡性非霍奇金淋巴瘤」——字面不含，
    但共享限定词「滤泡性」。判据两条，满足其一：
      1. 最长公共子串 ≥4 字（滤泡性淋巴瘤 / 复发或化疗耐药的滤泡性淋巴瘤）
      2. 病名前 3 字出现在原文里（滤泡性 → 滤泡性非霍奇金淋巴瘤）
    只按 3 字碎片匹配会误判：「性淋巴」在「滤泡性淋巴瘤」里也有，
    会让「慢性淋巴细胞白血病」的指南挂到滤泡性淋巴瘤上。
    """
    a, b = str(guide_name or ""), str(text or "")
    if not a or not b:
        return False
    for n in range(min(8, len(a)), 3, -1):
        for i in range(len(a) - n + 1):
            if a[i:i + n] in b:
                return True
    head = a[:3]
    return len(head) == 3 and head in b


def _ppt_guide_matches_disease(guide_name: str, indication_text: str) -> bool:
    """PPT 指南页的病名匹配：去掉括号补充后必须整段包含，或共享至少 4 字病名。
    不能沿用三分字前缀兜底（“嗜酸性”会把 EGPA 指南挂到 HES 行）。
    """
    def clean(value: str) -> str:
        text = re.sub(r"\s+", "", str(value or "")).lower()
        return re.sub(r"[\(（][^\)）]*[\)）]", "", text)

    guide = clean(guide_name)
    indication = clean(indication_text)
    if not guide or not indication:
        return False
    if guide in indication or indication in guide:
        return True
    for size in range(min(12, len(guide), len(indication)), 3, -1):
        if any(guide[i:i + size] in indication for i in range(0, len(guide) - size + 1)):
            return True
    return False


def _attach_ppt_guidelines(ppt_guidelines: list[dict], indications: list[dict]) -> None:
    """把 PPT 抽到的指南按“指南自带的病名”挂到对应适应症上。"""
    for ind in indications:
        if ind.get("guidelines"):
            continue
        full = str(ind.get("indication_full", ""))
        ind_short = str(ind.get("indication_short") or "")
        collected = []
        for guide in ppt_guidelines or []:
            guide_short = str(guide.get("indication_short") or "").strip()
            # 有病名就按病名对得上才算（指南自己写的是「慢性淋巴细胞白血病」，
            # 不能因为病名词典把 CLL 泛化成「淋巴瘤」就挂到滤泡性淋巴瘤上）
            if guide_short and not _ppt_guide_matches_disease(
                guide_short, ind_short + " " + full
            ):
                continue
            collected.extend(_pick_guidelines([guide], full, guide_short))
        merged = _merge_guidelines(collected)
        if merged:
            ind["guidelines"] = merged


def _drop_covered_web_inds(inds: list[dict], existing: list[dict]) -> list[dict]:
    return [ind for ind in inds if not _disease_covered(ind.get("indication_short", ""), existing)]


def _keep_recent_web_inds(inds: list[dict], cutoff: str) -> list[dict]:
    return [ind for ind in inds if _ym(ind.get("approval_date")) and _ym(ind.get("approval_date")) >= cutoff]


def _recent_cutoff() -> str:
    """网搜只补最近 12 个月新获批的适应症。"""
    day = datetime.now() - timedelta(days=365)
    return f"{day.year:04d}-{day.month:02d}"


def _ym(value) -> str:
    m = re.search(r"(\d{4})\D{0,3}(\d{1,2})", str(value or ""))
    if not m:
        return ""
    month = int(m.group(2))
    if not 1 <= month <= 12:
        return ""
    return f"{m.group(1)}-{month:02d}"


def _judge_origin_region(first_launch_country: str, approval_number: str, manufacturer: str) -> str:
    """国产/进口判定：优先 PDF 的“全球首个上市国家”，其次批准文号，最后厂家字典。"""
    country = str(first_launch_country or "").strip()
    if country:
        return "国产" if "中国" in country else "进口"
    number = str(approval_number or "").strip()
    if number.startswith("国药准字"):
        return "国产"
    mfr = normalize_manufacturer(manufacturer).lower()
    if mfr:
        for alias in ORIGIN_MFR_MAPPING:
            if alias in mfr:
                return "进口"
        return "国产"
    # 一点证据都没有就别猜：以前默认「国产」，NMPA 详情解析失败时就会给外企标成国产
    return ""



_COMPANY_NOISE = re.compile(r"(股份有限公司|有限责任公司|有限公司|集团|公司|制药|药业|医药|生物科技|生物技术|生物制药|\\(?-i:GmbH\\)?|Co\\.|Ltd\\.|Inc\\.|Corp\\.|AG|PLC)", re.I)


def _company_key(name: str) -> str:
    text = re.sub(r"[\\s，,。.\\(\)（）]", "", str(name or "")).lower()
    return _COMPANY_NOISE.sub("", text)


def _same_company(a: str, b: str) -> bool:
    """厂家是否同一个（「Baxter Oncology GmbH」vs「Baxter Deutschland GmbH」算同一家主体）。

    39药品通上同名药很多（安道生 / 德士古 / 普德…），说明书链接必须厂家对得上才能用。
    """
    ka, kb = _company_key(a), _company_key(b)
    if not ka or not kb:
        return False
    if ka == kb or ka in kb or kb in ka:
        return True
    # 英文公司名按第一个单词比（Baxter …）
    head_a, head_b = ka.split()[0] if " " in ka else ka, kb.split()[0] if " " in kb else kb
    return len(head_a) >= 4 and head_a == head_b


def _enrich_official(products: list[dict]) -> None:
    """对「网搜/百科」来的产品补官方信息：NMPA（商品名/厂家/剂型/规格）+ 目录集（批准日期）。

    有医保局申报材料的产品本身就有官方信息，不动它们。
    NMPA 建档出来的行（_from_nmpa）也不动：它是按厂家查的，再拿通用名去查会命中原研记录，
    把仿制行整批改写成原研（奈拉替尼 4 家仿制就是这么被合并没的）。
    """
    seen: dict[str, dict] = {}
    for prod in products:
        if prod.get("nhsa_pdf_url") or prod.get("nhsa_ppt_url") or prod.get("_from_nmpa"):
            continue
        generic = str(prod.get("generic_name") or "").strip()
        if not generic:
            continue
        if generic not in seen:
            try:
                seen[generic] = nmpa_source.lookup(generic) or {}
            except nmpa_source.NmpaError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("🏛️ [NMPA] %s 查询异常: %s", generic, exc)
                seen[generic] = {}
        nmpa = seen[generic]
        full_name = str(nmpa.get("product_name") or "").strip()
        brand = str(nmpa.get("brand_name") or "").strip() or str(prod.get("brand_name") or "").strip()
        existing_mfr = normalize_manufacturer(str(prod.get("manufacturer") or ""))
        nmpa_mfr = normalize_manufacturer(
            str(nmpa.get("holder") or nmpa.get("manufacturer") or "")
        )
        existing_brand = _norm_brand(str(prod.get("brand_name") or ""))
        nmpa_brand = _norm_brand(str(nmpa.get("brand_name") or ""))
        conflict = bool(
            (existing_mfr and nmpa_mfr and existing_mfr != nmpa_mfr
             and existing_mfr not in nmpa_mfr and nmpa_mfr not in existing_mfr)
            or (existing_brand and nmpa_brand and existing_brand != nmpa_brand
                and existing_brand not in nmpa_brand and nmpa_brand not in existing_brand)
        )
        if nmpa and conflict:
            logger.info(
                "🏛️ [NMPA] %s 网页厂家/商品名与官方不一致，跳过覆盖: %s/%s <> %s/%s",
                generic, prod.get("manufacturer"), prod.get("brand_name"),
                nmpa.get("manufacturer") or nmpa.get("holder"), nmpa.get("brand_name"),
            )
            continue
        catalog = {}
        try:
            catalog = catalog_source.lookup(full_name or generic, brand) or {}
        except Exception as exc:  # noqa: BLE001
            logger.warning("📗 [目录集] %s 查询异常: %s", generic, exc)
        if nmpa:
            prod["generic_name"] = full_name or generic
            prod["brand_name"] = brand
            prod["manufacturer"] = (nmpa_mfr
                                    or str(prod.get("manufacturer") or ""))
            prod["dosage_form"] = str(nmpa.get("dosage_form") or "").strip() or str(prod.get("dosage_form") or "")
            prod["specification"] = str(nmpa.get("specification") or "").strip() or str(prod.get("specification") or "")
            if nmpa.get("scope") == "境外生产药品":
                prod["origin_type"] = "原研"
                prod["origin_region"] = "进口"
            elif nmpa.get("scope") == "境内生产药品":
                prod["origin_region"] = prod.get("origin_region") or "国产"
        if catalog:
            prod["dosage_form"] = str(prod.get("dosage_form") or catalog.get("form") or "").strip()
            prod["specification"] = str(prod.get("specification") or catalog.get("spec") or "").strip()
            if not str(prod.get("manufacturer") or "").strip():
                prod["manufacturer"] = str(catalog.get("holder") or catalog.get("manufacturer") or "").strip()
            date = str(catalog.get("approve_date") or "")
            if date:
                prod["china_approval_date"] = f"不晚于{date[:4]}年"
                prod["data_note"] = ""


def _indication_full_key_for_output(ind: dict) -> str:
    text = str(ind.get("indication_full") or ind.get("indication_short") or "")
    text = re.sub(r"^(?:本品)?(?:也|还)?(?:适用于|用于)", "", text.strip())
    return re.sub(r"[\s，,。；;：:、（）()\[\]【】•·\-—]+", "", text)


def _canonical_indication_full_key(ind: dict) -> str:
    """全文比较键：去掉开头的疾病名/分型前缀，避免同一段全文因前缀不同被当成两条。"""
    text = str(ind.get("indication_full") or "")
    for field in ("indication_subtype", "indication_short"):
        name = str(ind.get(field) or "").strip()
        if not name:
            continue
        prefix = _indication_full_key_for_output({"indication_full": name})
        full_key = _indication_full_key_for_output({"indication_full": text})
        if prefix and full_key.startswith(prefix):
            text = full_key[len(prefix):]
            break
    return _indication_full_key_for_output({"indication_full": text})


def _strip_leading_disease_prefix(ind: dict) -> str:
    """PDF 正则抽取常保留「病名+本品…」前缀；显示/合并时把病名前缀去掉。"""
    full = str(ind.get("indication_full") or "")
    for field in ("indication_subtype", "indication_short"):
        name = str(ind.get(field) or "").strip()
        if not name or not full.startswith(name):
            continue
        rest = full[len(name):].lstrip("，,：:、 \t")
        if rest.startswith(("本品", "适用于", "用于", "与常规", "联合")):
            return rest
    return full


def _indication_short_key_for_output(ind: dict) -> str:
    short = str(ind.get("indication_short") or "").strip()
    return _normalize_disease_with_dict(short) or short


def _dedupe_product_indications(prod: dict) -> None:
    """同一产品内：去掉标点/前缀差异的重复；再丢掉包含同简称小条的“合并全文”行。"""
    items = [
        ind for ind in (prod.get("indications") or [])
        if str(ind.get("indication_short") or ind.get("indication_full") or "").strip()
    ]
    if len(items) < 2:
        prod["indications"] = items
        return

    standard_names = set(ALIASES_DICT.values())

    def _quality(ind: dict) -> tuple:
        short = str(ind.get("indication_short") or "").strip()
        subtype = str(ind.get("indication_subtype") or "").strip()
        return (
            1 if subtype and subtype != short else 0,
            len(subtype) if subtype and subtype != short else 0,
            1 if short in standard_names else 0,
            1 if str(ind.get("approval_date") or "").strip() else 0,
            len(short),
            len(str(ind.get("indication_full") or "")),
        )

    unique: list[dict] = []
    index_by_key: dict[tuple, int] = {}
    for ind in items:
        raw_short = str(ind.get("indication_short") or "").strip()
        normalized_short = _normalize_disease_with_dict(raw_short) or raw_short
        if normalized_short != raw_short:
            ind = {**ind, "indication_short": normalized_short}
        short_key = _indication_short_key_for_output(ind)
        subtype_raw = str(ind.get("indication_subtype") or "").strip()
        # 人群/年龄限定是区分不同获批行的关键，不能交给别名字典抹平
        if any(word in subtype_raw for word in indication_llm.AGE_MARKERS):
            subtype_key = subtype_raw
        else:
            subtype_key = _normalize_disease_with_dict(subtype_raw) or subtype_raw
        disease_key = subtype_key if subtype_key and subtype_key != short_key else short_key
        full_key = _canonical_indication_full_key(ind)
        key = (disease_key, full_key) if full_key else (disease_key, subtype_key, short_key)
        if key in index_by_key:
            old = unique[index_by_key[key]]
            if _quality(ind) > _quality(old):
                unique[index_by_key[key]] = ind
            continue
        index_by_key[key] = len(unique)
        unique.append(ind)

    kept: list[dict] = []
    for i, ind in enumerate(unique):
        full_key = _indication_full_key_for_output(ind)
        short_key = _indication_short_key_for_output(ind)
        redundant = False
        for j, other in enumerate(unique):
            if i == j or _indication_short_key_for_output(other) != short_key:
                continue
            other_key = _indication_full_key_for_output(other)
            if len(other_key) >= 8 and len(other_key) < len(full_key) and other_key in full_key:
                redundant = True
                break
        if not redundant:
            kept.append(ind)

    # 同一简称下若存在不同人群/年龄的获批行，给分型补上人群限定，避免同名同分型无法区分
    groups: dict[str, list[dict]] = {}
    for ind in kept:
        groups.setdefault(_indication_short_key_for_output(ind), []).append(ind)

    def _age_of(ind: dict) -> str:
        text = f"{ind.get('indication_full') or ''} {ind.get('indication_subtype') or ''}"
        return next((word for word in indication_llm.AGE_MARKERS if word in text), "")

    for group in groups.values():
        if len(group) < 2:
            continue
        ages = {_age_of(ind) for ind in group}
        ages.discard("")
        if len(ages) < 2:
            continue
        for ind in group:
            age = _age_of(ind)
            if not age:
                continue
            subtype = str(ind.get("indication_subtype") or "").strip()
            if age in subtype:
                continue
            base = subtype
            for word in (*indication_llm.AGE_MARKERS, "中重度", "重度", "轻度"):
                base = base.replace(word, "")
            base = base.strip() or _indication_short_key_for_output(ind)
            if base:
                ind["indication_subtype"] = f"{age}{base}"[:30]
    prod["indications"] = kept


def _is_pediatric_hbv_indication(ind: dict) -> bool:
    full = re.sub(r"\s+", "", str(ind.get("indication_full") or ""))
    return "HBV感染代偿性肝病" in full and "2岁至<18岁" in full


def _normalize_indication_outputs(products: list[dict]) -> None:
    """收尾：同产品去重；原研缺的儿童 HBV 适应症从同通用名产品补齐。"""
    for prod in products:
        _dedupe_product_indications(prod)

    pediatric: dict[str, list[dict]] = {}
    for prod in products:
        generic = str(prod.get("generic_name") or "").strip()
        for ind in prod.get("indications") or []:
            if _is_pediatric_hbv_indication(ind):
                pediatric.setdefault(generic, []).append(ind)

    for prod in products:
        if str(prod.get("origin_type") or "") != "原研":
            continue
        generic = str(prod.get("generic_name") or "").strip()
        candidates = pediatric.get(generic) or []
        if not candidates:
            continue
        existing = {
            (_indication_short_key_for_output(ind), _indication_full_key_for_output(ind))
            for ind in (prod.get("indications") or [])
        }
        seen_candidates: set[tuple] = set()
        for candidate in candidates:
            key = (
                _indication_short_key_for_output(candidate),
                _indication_full_key_for_output(candidate),
            )
            if key in seen_candidates:
                continue
            seen_candidates.add(key)
            if key in existing:
                continue
            copied = dict(candidate)
            copied["approval_date"] = ""
            copied.pop("approval_source", None)
            prod.setdefault("indications", []).append(copied)
            existing.add(key)


def _merge_duplicate_products(products: list[dict]) -> None:
    """官方信息补全后合并重复产品。

    非空商品名相同的产品视为同一产品（MAH 与生产企业写法不同也会合并）；没有商品名时仍按厂家区分，
    避免把不同厂家的仿制药误合。
    """
    grouped: dict[tuple, list[dict]] = {}
    order: list[tuple] = []
    for prod in products:
        generic = str(prod.get("generic_name") or "")
        brand = str(prod.get("brand_name") or "").strip()
        manufacturer = str(prod.get("manufacturer") or "")
        key = (generic, brand, "" if brand else manufacturer)
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(prod)

    def _rank(prod: dict) -> tuple:
        origin = str(prod.get("origin_type") or "")
        origin_rank = 0 if origin == "原研" else 1 if origin == "改良型新药" else 2
        has_official = 0 if (prod.get("nhsa_pdf_url") or prod.get("nhsa_ppt_url")) else 1
        return (
            origin_rank,
            has_official,
            -len(prod.get("indications") or []),
            -len(str(prod.get("brand_name") or "")),
        )

    merged_products: list[dict] = []
    for key in order:
        items = grouped[key]
        if len(items) == 1:
            merged_products.append(items[0])
            continue
        base = min(items, key=_rank)
        existing = {_indication_key(x) for x in base.get("indications") or []}
        for prod in items:
            if prod is base:
                continue
            for ind in prod.get("indications") or []:
                if _indication_key(ind) not in existing:
                    base.setdefault("indications", []).append(ind)
                    existing.add(_indication_key(ind))
            for field in ("china_approval_date", "dosage_form", "specification",
                          "nhsa_pdf_url", "nhsa_ppt_url", "manual_url", "price_market"):
                if not str(base.get(field) or "").strip() and str(prod.get(field) or "").strip():
                    base[field] = prod[field]
            if not base.get("_nmpa_reg_no") and prod.get("_nmpa_reg_no"):
                base["_nmpa_reg_no"] = prod.get("_nmpa_reg_no")
        merged_products.append(base)
    if len(merged_products) != len(products):
        logger.info("🔗 合并重复产品: %d → %d", len(products), len(merged_products))
    products[:] = merged_products


_VENDOR_PDF_URL_RE = re.compile(r"^https?://\S+\.pdf(?:[?#]\S*)?$", re.I)
_VENDOR_MAX_PER_QUERY = 6      # 每次查询最多收几份官网说明书（原研 1 + 仿制 5 都能覆盖）
_VENDOR_MAX_CANDIDATES = 8     # 每个产品最多看几个候选链接
_VENDOR_MAX_DOWNLOADS = 4      # 真正下载最多几个（先筛后下）


def _pdf_first_page_text(pdf_bytes: bytes, pages: int | None = None) -> str:
    """整份说明书的文本（默认全部页：「生产企业」常印在最后一页）。"""
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        total = doc.page_count if pages is None else min(pages, doc.page_count)
        text = "".join(doc[i].get_text() for i in range(total))
        doc.close()
        return text
    except Exception:  # noqa: BLE001
        return ""


def _pdf_identity(text: str) -> dict:
    """说明书的「通用名称 / 商品名称 / 企业名称」，用来确认这份 PDF 是谁的。

    通用名/商品名只看开头（正文里会再出现），企业名称整份找（大厂都印在最后一页）。
    """
    full = re.sub(r"[ \t]+", " ", str(text or ""))[:60000]
    head = full[:4000]
    next_label = re.compile(
        r"\s{2,}|\n|(?:通用名称|通用名|商品名称|商品名|英文名称|汉语拼音|企业名称|生产企业|上市许可持有人)[：:]")

    def pick(source: str, *labels: str) -> str:
        for label in labels:
            match = re.search(label + r"[：:]\s*", source)
            if not match:
                continue
            rest = source[match.end():]
            stop = next_label.search(rest)
            value = (rest[: stop.start()] if stop else rest).strip(" ：:,，;；。")
            if value and not re.fullmatch(r"[-—_\s]*", value):
                return value
        return ""

    return {
        "generic": pick(head, r"通用名称", r"通用名", r"药品名称"),
        "brand": pick(head, r"商品名称", r"商品名"),
        "company": pick(full, r"企业名称", r"生产企业", r"上市许可持有人", r"生产厂商"),
    }


def _same_brand(left: str, right: str) -> bool:
    a, b = _norm_brand(left), _norm_brand(right)
    return bool(a and b and (a == b or a in b or b in a))


def _domain_matches_manufacturer(url: str, manufacturer: str) -> bool:
    """网址域名能不能对上厂家（henlius.com ↔ 复宏汉霖、pierre-fabre.com ↔ 皮尔法伯）。

    PDF 内文没印企业名称时（国外说明书常见），拿域名做第二证据。
    """
    from urllib.parse import urlparse

    host = urlparse(str(url or "")).netloc.lower()
    if not host or not manufacturer:
        return False
    flat = re.sub(r"[^a-z0-9]+", "", host)
    aliases = {alias.lower() for alias, standard in ORIGIN_MFR_MAPPING.items()
               if standard == normalize_manufacturer(manufacturer)}
    aliases.add(str(manufacturer).lower())
    for alias in aliases:
        token = re.sub(r"[^a-z0-9]+", "", alias)
        if len(token) >= 4 and token in flat:
            return True
    return False


def _vendor_manual_matches(prod: dict, identity: dict, url: str = "") -> bool:
    """这份官网 PDF 能不能给这一行用：通用名要对上，企业要对上，商品名不能打架。

    企业证据：优先看 PDF 内文的「企业名称」；内文没印时，退回看域名是不是厂家官网。
    """
    generic = str(prod.get("generic_name") or "")
    brand = str(prod.get("brand_name") or "")
    manufacturer = str(prod.get("manufacturer") or "")
    if not identity.get("generic") or not _same_generic(identity["generic"], generic):
        return False
    company = str(identity.get("company") or "")
    if company:
        if not manufacturer or not _same_company(company, manufacturer):
            return False
    elif not (manufacturer and _domain_matches_manufacturer(url, manufacturer)):
        return False
    if brand and identity.get("brand") and not _same_brand(brand, identity["brand"]):
        return False
    return True


def _download_pdf(url: str) -> bytes | None:
    try:
        resp = requests.get(url, headers=FILE_HEADERS, timeout=25)
        if resp.status_code == 200 and resp.content[:4] == b"%PDF":
            return resp.content
        logger.info("📄 [官网说明书] 不是 PDF: %s (%s)", url, resp.status_code)
    except Exception as exc:  # noqa: BLE001
        logger.info("📄 [官网说明书] 下载失败 %s: %s", url, exc)
    return None


def _save_vendor_manual(url: str, pdf_bytes: bytes) -> str:
    """存到和 CDE 同一个目录（v 前缀），返回前端能直接打开的相对地址。"""
    os.makedirs(cde_source.MANUAL_DIR, exist_ok=True)
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:32]
    path = os.path.join(cde_source.MANUAL_DIR, f"v{digest}.pdf")
    if not os.path.exists(path):
        with open(path, "wb") as handle:
            handle.write(pdf_bytes)
    return f"/manual/v{digest}"


def _cached_vendor_pdf(url: str) -> bytes | None:
    """同一个 URL 之前存过就直接读本地，不重复下载。"""
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:32]
    path = os.path.join(cde_source.MANUAL_DIR, f"v{digest}.pdf")
    if os.path.isfile(path):
        with open(path, "rb") as handle:
            return handle.read()
    return None


def _head_is_pdf(url: str) -> bool:
    """下载前先探一下：404/不是 PDF/太大就别下。服务器不支持 HEAD 时不挡路。"""
    try:
        resp = requests.head(url, headers=FILE_HEADERS, timeout=8, allow_redirects=True)
    except Exception:  # noqa: BLE001
        return True
    if resp.status_code >= 400:
        logger.info("📄 [官网说明书] HEAD %s，跳过", resp.status_code)
        return False
    ctype = str(resp.headers.get("Content-Type") or "").lower()
    length = int(resp.headers.get("Content-Length") or 0)
    if "pdf" in ctype:
        return length <= 30 * 1024 * 1024
    return not ctype  # 没给类型就交给下载后的 %PDF 校验


def _vendor_candidates(prod: dict, results: list[dict]) -> list[dict]:
    """搜索结果里挑出候选 PDF：先按标题筛，再按「域名能不能对上厂家」排序。"""
    generic = str(prod.get("generic_name") or "").strip()
    brand = str(prod.get("brand_name") or "").strip()
    manufacturer = str(prod.get("manufacturer") or "").strip()
    picked: list[dict] = []
    seen: set[str] = set()
    for item in results or []:
        url = str(item.get("url") or "").strip()
        title = str(item.get("title") or "")
        if not url or url in seen or not _VENDOR_PDF_URL_RE.match(url):
            continue
        seen.add(url)
        # 标题里要有通用名或商品名；标题为空时不下结论（交给内文校验）
        if title and generic not in title and (not brand or brand not in title):
            continue
        picked.append({"url": url, "title": title})
    picked.sort(key=lambda item: 0 if _domain_matches_manufacturer(item["url"], manufacturer) else 1)
    return picked[:_VENDOR_MAX_CANDIDATES]


def _fetch_vendor_manual(prod: dict) -> tuple[str, dict, bytes]:
    """用浏览器搜「通用名 + 商品名 说明书」，先筛后下，下载后按内文校验厂家。

    顺序：搜索结果 → 标题筛 + 官网域名优先 → HEAD 探活 → 下载/读本地缓存 → 内文校验。
    为什么不用搜索 API：实测它搜不到复宏汉霖这类中文官网的说明书 PDF，
    同样的词在 Bing 网页版第一条就是。所以先走浏览器搜索，搜不到再退回搜索 API。
    返回 ("/manual/v-hash", 内文身份, PDF 字节)；找不到或校验不通过返回 ("", {}, b"")。
    """
    generic = str(prod.get("generic_name") or "").strip()
    brand = str(prod.get("brand_name") or "").strip()
    manufacturer = str(prod.get("manufacturer") or "").strip()
    if not generic or not manufacturer:
        return "", {}, b""
    # 通用名加引号：不加引号时 Bing 会把「马来酸…」模糊成「马来西亚」，结果全是旅游页
    queries = [
        " ".join(part for part in (f'"{generic}"', brand, "说明书 pdf") if part),
        " ".join(part for part in (generic, brand, "说明书 pdf") if part),
        " ".join(part for part in (generic, "说明书 pdf") if part),
    ]
    results: list[dict] = []
    for query in queries:
        results = browser_search.search_results(query, limit=12)
        if any(_VENDOR_PDF_URL_RE.match(str(item.get("url") or "")) for item in results):
            break
    if not results:
        results = [{"url": str(h.get("url") or ""), "title": str(h.get("title") or "")}
                   for h in (ds_search(f"{generic} {brand} 说明书 pdf", 5) or [])]
    downloads = 0
    for item in _vendor_candidates(prod, results):
        url = item["url"]
        pdf = _cached_vendor_pdf(url)
        if pdf is None:
            if downloads >= _VENDOR_MAX_DOWNLOADS:
                break
            if not _head_is_pdf(url):
                continue
            downloads += 1
            pdf = _download_pdf(url)
        if not pdf:
            continue
        identity = _pdf_identity(_pdf_first_page_text(pdf))
        if not _vendor_manual_matches(prod, identity, url):
            logger.info("📄 [官网说明书] 厂家/药名对不上，跳过: %s | %s / %s",
                        url, identity.get("company"), identity.get("generic"))
            continue
        logger.info("📄 [官网说明书] 收录: %s / %s / %s",
                    generic, prod.get("brand_name") or identity.get("brand") or "", url)
        return _save_vendor_manual(url, pdf), identity, pdf
    return "", {}, b""


def _fill_brand_from_dxy_hit(prod: dict, hit: dict | None) -> None:
    """NMPA 没填商品名时，用厂家匹配上的丁香说明书补；厂家对不上不补。"""
    if not hit or str(prod.get("brand_name") or "").strip():
        return
    brand = _clean_brand_name(str(hit.get("brand_name") or ""))
    if not brand or not _is_chinese_brand(brand):
        return
    if _brand_is_manufacturer_like(brand, str(prod.get("manufacturer") or "")):
        return
    generic = str(prod.get("generic_name") or "").strip()
    if not _brand_matches_generic(generic, brand):
        return
    hit_mfr = normalize_manufacturer(str(hit.get("manufacturer") or ""))
    row_mfr = normalize_manufacturer(str(prod.get("manufacturer") or ""))
    if hit_mfr and row_mfr and not _same_company(hit_mfr, row_mfr):
        return
    prod["brand_name"] = brand


def _fill_manual_links(products: list[dict]) -> None:
    """补说明书链接：官网 PDF > CDE > 丁香；39 不再提供说明书链接。"""
    vendor_budget = _VENDOR_MAX_PER_QUERY
    for prod in products:
        generic = str(prod.get("generic_name") or "").strip()
        manufacturer = str(prod.get("manufacturer") or "").strip()
        if not generic:
            continue
        existing = str(prod.get("manual_url") or "").strip()
        existing_source = str(prod.get("manual_source") or "").strip()
        url = ""
        # 1) 厂家/官网 PDF：能证明是这家企业的才用
        if existing_source != "vendor" and vendor_budget > 0:
            vendor_url, identity, _pdf = _fetch_vendor_manual(prod)
            if vendor_url:
                url = vendor_url
                prod["manual_source"] = "vendor"
                vendor_budget -= 1
                # 境内批件常常没登商品名，官网说明书里写了就补上
                if not str(prod.get("brand_name") or "").strip() and identity.get("brand"):
                    prod["brand_name"] = _clean_brand_name(identity["brand"]) or ""
        # 2) CDE
        found = None
        if not url and existing_source not in ("cde", "dxy") and existing:
            url = existing
        if not url:
            try:
                found = cde_source.fetch_manual_link(generic, manufacturer)
            except Exception as exc:  # noqa: BLE001
                logger.warning("📘 [CDE] %s 说明书链接查询异常: %s", generic, exc)
                found = None
            if found:
                url = found.get("pdf_rel") or found.get("detail_url", "")
                prod["manual_source"] = "cde"
        # 3) 丁香用药助手
        if not url:
            hit = _dxy_search_leaflet(prod)
            if hit:
                _fill_brand_from_dxy_hit(prod, hit)
            if hit and hit.get("url"):
                url = str(hit["url"])
                prod["manual_source"] = "dxy"
        if url:
            prod["manual_url"] = url
            if found:
                prod["manual_file"] = found.get("manual_file", "")

    # 仿制药没有自己的说明书：挂原研说明书，并明确标注「参考原研」
    originator = next(
        (p for p in products if p.get("origin_type") == "原研" and p.get("manual_url")),
        None,
    )
    if not originator:
        return
    for prod in products:
        if prod is originator or prod.get("manual_url"):
            continue
        if str(prod.get("origin_type") or "") != "仿制":
            continue
        prod["manual_url"] = str(originator.get("manual_url") or "")
        prod["manual_source"] = "origin_ref"
        _add_data_note(prod, "参考原研")


_BAIKE_FORM_SUFFIXES = ("注射液", "片", "胶囊", "颗粒", "口服液", "散", "丸", "乳膏", "滴眼液", "栓", "凝胶")


def _baike_name_variants(generic_name: str) -> list[str]:
    """百科词条通常带剂型（环磷酰胺查不到，注射用环磷酰胺 才命中），按剂型后缀逐个试。"""
    base = str(generic_name or "").strip()
    if not base:
        return []
    names = [base]
    if not base.startswith("注射用"):
        names.append("注射用" + base)
    for suffix in _BAIKE_FORM_SUFFIXES:
        if not base.endswith(suffix):
            names.append(base + suffix)
    return list(dict.fromkeys(names))


def _clean_web_brand(value: str, generic_name: str) -> str:
    """百科的 brand_cn 常返回「注射用环磷酰胺」这种通用名，得挡掉。"""
    brand = _clean_brand_name(value or "")
    if not brand or not _is_chinese_brand(brand):
        return ""
    if re.search(r"注射|片|胶囊|颗粒|口服|滴眼|栓|散|丸|乳膏", brand):
        return ""
    if generic_name and (generic_name in brand or brand in generic_name):
        return ""
    return brand


def _brand_is_manufacturer_like(brand: str, manufacturer: str) -> bool:
    """商品名里带着厂家名/公司属性时，不把它当商品名（如「上海吉利德」）。"""
    b = re.sub(r"[\s®™（）()]", "", str(brand or "")).lower()
    if not b:
        return False
    m = re.sub(r"[\s（）()]", "", normalize_manufacturer(str(manufacturer or ""))).lower()
    if m and (m in b or b in m):
        return True
    return bool(re.search(r"(药业|制药|医药|公司|集团|生物科技|生物技术|生物制药)$", str(brand or "")))


def _brand_from_drug_title(title: str, generic_name: str = "") -> str:
    """从「通用名（商品名）」这种标题里取商品名，不把剂型/规格/厂家当品牌。"""
    text = str(title or "")
    candidates = re.findall(r"[（(]([^（）()]{1,12})[）)]", text)
    match = re.search(r"(?:商品名|商品名称)[：:]\s*([^\s（(]{1,12})", text)
    if match:
        candidates.append(match.group(1))
    for raw in candidates:
        brand = _clean_brand_name(raw)
        if not brand or not _is_chinese_brand(brand) or not _is_plausible_brand(brand):
            continue
        if generic_name and (brand in generic_name or generic_name in brand):
            continue
        if re.search(r"(药业|制药|医药|公司|集团|生物科技|生物技术|生物制药"
                     r"|上海|北京|天津|广州|江苏|浙江|广东|山东|安徽|四川|吉林)", brand):
            continue
        return brand
    return ""


def _add_data_note(prod: dict, note: str) -> None:
    note = str(note or "").strip()
    if not note:
        return
    parts = [x.strip() for x in re.split(r"[；;]", str(prod.get("data_note") or "")) if x.strip()]
    if note in parts:
        return
    parts.append(note)
    prod["data_note"] = "；".join(parts)


def _dxy_search_leaflet(prod: dict) -> dict | None:
    """按商品名/厂家找丁香说明书；找不到就返回 None，绝不退回第一条。"""
    generic = str(prod.get("generic_name") or "").strip()
    brand = str(prod.get("brand_name") or "").strip()
    manufacturer = str(prod.get("manufacturer") or "").strip()
    attempts = []
    if brand:
        attempts.append(brand)
    if generic and generic not in attempts:
        attempts.append(generic)
    for name in attempts:
        try:
            hit = dxy_source.search(name, manufacturer, brand=brand, strict=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("💊 [丁香] %s 搜索异常: %s", name, exc)
            continue
        if hit and hit.get("url"):
            return hit
    return None


def _indication_key(item: dict) -> str:
    return re.sub(r"\s", "", str(item.get("indication_full") or item.get("indication_short") or ""))


def _indication_norm_key(text: str) -> str:
    """适应症全文/治疗方案的比较键：去掉空白、标点和“•”分隔符。"""
    value = re.sub(r"^\s*\d+\s*[.、]\s*", "", str(text or ""))
    return re.sub(r"[\s，,。；;：:、（）()•\-—.]", "", value)


def _plan_removed_indication(body: str, date: str = "") -> dict:
    """医保申报材料里的「申请调出适应症」转成一条适应症行。"""
    return {
        "indication_short": _normalize_disease_with_dict(
            disease_short_from_full(body) or _short_from_indication_text(body)
        ),
        "specification": "",
        "indication_full": body,
        "approval_country": "中国",
        "approval_date": _validate_date(date),
        "dosage_full": "",
        "guidelines": [],
        "_from_plan_remove": True,
    }


def _build_product_from_web(generic_name: str, products: list[dict]) -> None:
    """老药/仿制药没有医保局申报材料时，用百科 + 网搜把适应症补全。

    这类药（例如环磷酰胺）在医保局没有申报材料，原来的流程只找「最近一年新增适应症」，
    常常只摸到 1 条，甚至整条消失（前端「未查到」）。这里补一次「不限时间的全部适应症」。

    触发条件：一个产品都没有，或者**全是没申报材料的网搜行且适应症总数 < 3**（怕把 1 条当全量）。

    信息结合两个来源（铁律：网搜第一步先百科）：
      1. 百度百科（按剂型变体试：环磷酰胺 → 注射用环磷酰胺）→ 商品名 / 上市时间
      2. ds_search 摘要 → 适应症列表（百科常常只给一整句，结构化不如搜出来的）
    """
    if not generic_name:
        return
    thin_only = all(not (p.get("nhsa_pdf_url") or p.get("nhsa_ppt_url")) for p in products)
    total = sum(len(p.get("indications") or []) for p in products)
    if products and not (thin_only and total < 3):
        return

    # 1) NMPA 官方数据先查：商品名、剂型、规格、持有人最准；
    #    在「境外生产药品」里查到的就是进口原研（用户口径）
    nmpa = nmpa_source.lookup(generic_name) or {}
    origin_type = "原研" if nmpa.get("scope") == "境外生产药品" else ""
    origin_region = "进口" if nmpa.get("scope") == "境外生产药品" else ("国产" if nmpa else "")
    brand = str(nmpa.get("brand_name") or "").strip()
    dosage_form = str(nmpa.get("dosage_form") or "").strip()
    specification = str(nmpa.get("specification") or "").strip()
    manufacturer = str(nmpa.get("manufacturer") or nmpa.get("holder") or "").strip()
    # 通用名换成官方全称（环磷酰胺 → 注射用环磷酰胺），后面所有检索都用这个全称
    official_name = str(nmpa.get("product_name") or "").strip()
    full_name = official_name or generic_name

    # 2) 用药助手（优先级高于百科）：说明书最全，含自身免疫病/器官移植这类非肿瘤适应症
    dxy = None
    try:
        hit = dxy_source.search(full_name, manufacturer)
        if hit:
            dxy = dxy_source.fetch(hit["url"])
    except Exception as exc:  # noqa: BLE001
        logger.warning("💊 [用药助手] 抓取失败 %s: %s", full_name, exc)

    # 2.1) 医学百科：说明书全文页，DXY 失败时补适应症/用法用量
    yixue = None
    try:
        yixue = yixue_source.fetch_drug(full_name, brand=brand)
    except Exception as exc:  # noqa: BLE001
        logger.warning("📚 [医学百科] 抓取失败 %s: %s", full_name, exc)

    # 3) 百科：先拿 NMPA 的商品名查（安道生），查不到再按通用名 + 剂型变体挨个试
    approval_date = ""
    names = ([brand] if brand else []) + _baike_name_variants(full_name)
    for variant in dict.fromkeys(names):
        found = baike_source.fetch_drug(variant)
        if not found:
            continue
        brand = brand or _clean_web_brand(str(found.get("brand_cn") or ""), generic_name)
        approval_date = _validate_web_date(found.get("china_approval_date") or "") or approval_date
        break

    # 3) 39药品通：商品名/通用名都试，拿说明书正文（适应症、用法用量、厂家、批准文号）
    ypk = ypk39_source.fetch(brand) if brand else None
    if not ypk:
        ypk = ypk39_source.fetch(full_name)
    ypk_usage = ""
    ypk_manual = ""
    if ypk:
        manufacturer = manufacturer or str(ypk.get("manufacturer") or "").strip()
        ypk_usage = str(ypk.get("usage") or "").strip()
        ypk_manual = str(ypk.get("manual_url") or "").strip()
        if not brand:
            brand = _clean_web_brand(str(ypk.get("title", "")), generic_name)
    if not brand and yixue:
        brand = _clean_web_brand(str(yixue.get("brand_cn") or ""), generic_name)
    if not ypk_usage and yixue:
        ypk_usage = str(yixue.get("usage") or "").strip()

    # 4) 网搜摘要：上市时间兜底；适应症只接受 CDE 说明书 / 丁香用药助手 / 医学百科
    web = _collect_web_indications(full_name, "")
    # 说明书那句「对 A、B、C 有较好的疗效」直接拆出来的病名最全，优先用；
    # 大模型只用来补它没覆盖到的
    parsed: list[str] = []
    for source_text in (
        str((dxy or {}).get("indications") or ""),
        "；".join(str(name) for name in (yixue or {}).get("indications") or []),
    ):
        for name in _parse_indications_from_text(source_text):
            if name not in parsed:
                parsed.append(name)
    indications = [{"indication_short": n, "indication_full": n,
                    "approval_country": "中国", "approval_date": ""} for n in parsed]
    # 适应症只接受 CDE 说明书 / 丁香用药助手 / 医学百科；没有就留空，不用百度百科/39/网搜摘要硬填。
    brand = brand or web["brand"]
    manufacturer = manufacturer or web["manufacturer"]
    source = ""
    # 官方批准日期（《中国上市药品目录集》，优先参比制剂那条）最可信
    catalog = catalog_source.lookup(full_name, brand) or {}
    if catalog.get("approve_date"):
        year = str(catalog["approve_date"])[:4]
        approval_date = f"不晚于{year}年"
    # 目录集里同一行还带着 剂型/规格/厂家，缺什么就补什么（官方数据优先）
    if catalog:
        dosage_form = dosage_form or str(catalog.get("form") or "").strip()
        specification = specification or str(catalog.get("spec") or "").strip()
        if not manufacturer:
            manufacturer = str(catalog.get("holder") or catalog.get("manufacturer") or "").strip()
    if not approval_date:
        approval_date = web["listing_date"]
    if not approval_date:
        approval_date, source = _lookup_listing_date(full_name, brand)
    if not indications:
        logger.info("🌐 网搜建档：%s 没拿到适应症", generic_name)
        return

    if products:
        # 已有网搜行：把全量适应症合并进去（按全文去重），别多出一行重复的
        first = products[0]
        existing = {_indication_key(x) for x in first.get("indications") or []}
        merged = list(first.get("indications") or [])
        for item in indications:
            if _indication_key(item) not in existing:
                merged.append(item)
        first["indications"] = merged
        first["brand_name"] = first.get("brand_name") or brand
        first["china_approval_date"] = first.get("china_approval_date") or approval_date
        if approval_date and not first.get("china_approval_date"):
            first["china_approval_date"] = approval_date
            first["data_note"] = _NOTE_LISTING_APPROX
        if ypk_usage:
            for item in first.get("indications") or []:
                item.setdefault("dosage_full", ypk_usage)
        if ypk_manual:
            first.setdefault("_ypk_manual", {"url": ypk_manual,
                            "manufacturer": str((ypk or {}).get("manufacturer") or ""),
                            "title": str((ypk or {}).get("title") or "")})
        if nmpa:
            first["origin_type"] = first.get("origin_type") or origin_type
            first["origin_region"] = first.get("origin_region") or origin_region
            first["dosage_form"] = first.get("dosage_form") or dosage_form
            first["specification"] = first.get("specification") or specification
            first["manufacturer"] = first.get("manufacturer") or manufacturer
        logger.info("🌐 网搜建档：%s 合并后 %d 条适应症，上市时间=%s",
                    generic_name, len(merged), first["china_approval_date"] or "未找到")
        return

    listing_note = _NOTE_LISTING_APPROX if (approval_date and not catalog.get("approve_date")) else ""
    products.append({
        "generic_name": full_name,
        "brand_name": brand,
        "manufacturer": manufacturer, "origin_type": origin_type, "origin_region": origin_region,
        "price_market": "",
        "china_approval_date": approval_date,
        "data_note": listing_note,
        "_ypk_manual": {"url": ypk_manual,
                          "manufacturer": str((ypk or {}).get("manufacturer") or ""),
                          "title": str((ypk or {}).get("title") or "")},
        "dosage_form": dosage_form, "specification": specification,
        "indications": [{**item, "dosage_full": ypk_usage} if ypk_usage else item for item in indications],
        "nhsa_pdf_url": "", "nhsa_ppt_url": "", "_from_web": True,
    })
    logger.info("🌐 网搜建档：%s 建了 1 条基础行，%d 条适应症，上市时间=%s",
                full_name, len(indications), approval_date or "未找到")


_INDICATION_WRAP_TAIL = re.compile(r"(均?有?一定的?疗效|均?有较好的疗效|均?有良好疗效|均有效|有效)$")


def _clean_indication_text(text: str) -> str:
    """把「对卵巢癌有一定的疗效」这种说明句剥成纯病名。"""
    value = str(text or "").strip()
    value = re.sub(r"^(?:对|对于|用于|适用于)", "", value)
    value = _INDICATION_WRAP_TAIL.sub("", value)
    return value.strip("，。；、： ")


_DISEASE_TAIL_RE = re.compile(r"(癌|瘤|病|症|炎|血症|综合征|肌无力|哮喘|感染|纤维化|硬化|息肉|白血病|淋巴瘤|骨髓瘤)$")


def _looks_like_disease(text: str) -> bool:
    value = str(text or "").strip()
    return 2 <= len(value) <= 20 and bool(_DISEASE_TAIL_RE.search(value))


def _parse_indications_from_text(text: str) -> list[str]:
    """从说明书那句话里直接拆病名，不依赖大模型。

    「对恶性淋巴瘤、急性或慢性淋巴细胞白血病、多发性骨髓瘤有较好的疗效，
      对乳腺癌、睾丸肿瘤…及骨肉瘤均有一定的疗效」
    → 恶性淋巴瘤 / 急性或慢性淋巴细胞白血病 / 多发性骨髓瘤 / 乳腺癌 / … / 骨肉瘤
    """
    raw = str(text or "")
    numbered_parts = _split_numbered_sections(raw)
    if len(numbered_parts) > 1:
        numbered: list[str] = []
        for part in numbered_parts:
            short = _short_from_numbered_section(part)
            if short and _looks_like_disease(short) and short not in numbered:
                numbered.append(short)
        if numbered:
            return numbered
    names: list[str] = []
    for clause in re.split(r"[。；;\n]", raw):
        cleaned = _clean_indication_text(clause)
        if not cleaned:
            continue
        for part in re.split(r"[、，,]|及|和", cleaned):
            part = _clean_indication_text(part)
            if _looks_like_disease(part) and part not in names:
                names.append(part)
    return names


def _collect_web_indications(generic_name: str, extra_material: str = "") -> dict:
    """ds_search 摘要 + 说明书正文交给大模型抽「不限时间」的全部适应症，顺带取上市时间。"""
    empty = {"indications": [], "brand": "", "manufacturer": "", "listing_date": ""}
    hits = ds_search(f"{generic_name} 说明书 适应症 首次上市时间 商品名 厂家", 6)
    if extra_material:
        hits = list(hits or []) + [{"title": "39药品通说明书", "content": extra_material}]
    if not hits:
        return empty
    prompt = f"""从资料里提取【{generic_name}】的基础信息。严格输出 JSON：
{{"brand_name":"中文商品名，没有就留空","manufacturer":"","china_listing_date":"该药在中国首次上市/进口的日期(YYYY-MM，没有就留空)",
 "indications":[{{"indication_short":"极简病名","indication_full":"纯病名，不含「对…有…疗效」这类话"}}]}}
【死命令】
1. 只提取资料里明确属于【{generic_name}】的内容；资料讲的是别的药就返回空数组。
2. 说明书里一句「对 A、B、C 有较好的疗效」要**拆成 A、B、C 三条**，indication_full 只写病名本身。
3. 不要编造；资料里出现过多少个病名就给多少条。
4. china_listing_date 只认「首次上市 / 首次进口 / 首次获批」的日期；只是「适应症获批」的日期不要填。
资料：{hits}"""
    result = _call_llm(prompt, WebBaseInfoResult, stage="web")
    if not result:
        return empty
    out = []
    for item in result.indications:
        full = _clean_indication_text(str(item.get("indication_full") or ""))
        short = _clean_indication_text(str(item.get("indication_short") or ""))
        if not full and not short:
            continue
        # 「乳腺癌、睾丸肿瘤、卵巢癌」这种并列还要再拆开
        parts = [p.strip() for p in re.split(r"[、，,；;]", full) if len(p.strip()) >= 2]
        if len(parts) > 1:
            for part in parts:
                out.append({"indication_short": part, "indication_full": part,
                            "approval_country": "中国", "approval_date": ""})
            continue
        out.append({"indication_short": short or full[:20], "indication_full": full or short,
                    "approval_country": "中国", "approval_date": ""})
    return {
        "indications": out,
        "brand": _clean_web_brand(str(result.brand_name or ""), generic_name),
        "manufacturer": _local_simplify_manufacturer(result.manufacturer or ""),
        "listing_date": _validate_web_date(str(result.china_listing_date or "")),
    }


_NOTE_LISTING_APPROX = "上市时间可能早于本条返回时间"
_NOTE_OLD_ORIGINATOR = "该药品上市时间较早，仅返回进口原研药信息"
_NOTE_OLD_GENERIC = "该药品上市时间较早，仅有网搜信息，上市时间待核实"
_NOTE_OLD_DRUG = "该药品上市时间较早，可查询信息较少，注意甄别"


def _validate_web_date(value: str) -> str:
    """网搜到的上市时间：有月份给 YYYY-MM，只有年份给「YYYY年」（老药常见，别硬编月份）。"""
    text = str(value or "").strip()
    m = re.search(r"(19\d{2}|20\d{2})\D{0,3}(\d{1,2})?", text)
    if not m:
        return ""
    year = int(m.group(1))
    month = int(m.group(2) or 0)
    now = datetime.now()
    if not 1950 <= year <= now.year:
        return ""
    if not month:
        return f"{year}年"
    if not 1 <= month <= 12:
        return ""
    return f"{year}-{month:02d}"


def _match_source(value: str, hits: list[dict]) -> str:
    """把大模型给的来源（链接或站点名）对回搜索结果里的真实 URL，对不上就留空。"""
    text = str(value or "")
    urls = [str(h.get("url") or "") for h in hits or []]
    match = re.search(r"https?://[^\s\"'）)，,]+", text)
    if match:
        url = match.group(0).rstrip("。；;")
        if url in urls:
            return url
        domain = url.split("/")[2] if url.count("/") >= 2 else ""
        for candidate in urls:
            if domain and domain in candidate:
                return candidate
        return url
    # 只给了站点名（如「肿瘤药品网」）时，按标题里出现的站点名匹配
    for hit in hits or []:
        title = str(hit.get("title") or "")
        if text and text[:6] and text[:6] in title:
            return str(hit.get("url") or "")
    return ""


def _lookup_listing_date(generic_name: str, brand: str = "") -> tuple[str, str]:
    """查「这个通用名在中国最早上市」的时间，返回 (日期, 来源链接)。

    口径按用户定的 B：**按通用名**，不是按商品名。
    例：环磷酰胺 → 1987 年首次在国内获批（不是安道生 2001 年进口的时间）。
    只认中国境内；美国/德国/日本上市不算。老药年份说法多，必须带来源让人工核。
    """
    query = f"{generic_name} 国内上市时间 最早 首次获批 批准 通用名".replace("  ", " ").strip()
    hits = ds_search(query, 6)
    if not hits:
        return "", ""
    prompt = f"""从资料里找【{generic_name}】这个通用名在中国最早上市（首次获批/首次进口）的年份。只输出 JSON：
{{"china_listing_date":"YYYY-MM，只有年份就写 YYYY，找不到留空","source":"支撑这条日期的资料链接(URL)"}}
【死命令】
1. 按**通用名**算，不限厂家、不限商品名（{brand or "无商品名"}是其中一个商品）；取这个药在国内最早的那一年。
2. 只要中国境内；美国、德国、日本等其他国家的上市时间不算。
3. 只是某个适应症、某个规格的获批日期不算药品上市时间。
4. source 必须是资料里真实出现的链接，不要编。
资料：{hits}"""
    result = _call_llm(prompt, WebBaseInfoResult, stage="web")
    if not result:
        return "", ""
    date = _validate_web_date(str(result.china_listing_date or ""))
    source = _match_source(str(getattr(result, "source", "") or ""), hits)
    return date, source


def _mark_low_source_products(products: list[dict]) -> None:
    """没有医保局申报材料、又找不到上市时间的行，给一句数据来源说明。"""
    for prod in products:
        if prod.get("nhsa_pdf_url") or prod.get("nhsa_ppt_url"):
            continue
        if str(prod.get("china_approval_date") or "").strip():
            continue
        is_origin = prod.get("origin_type") == "原研" or prod.get("origin_region") == "进口"
        prod["data_note"] = _NOTE_OLD_ORIGINATOR if is_origin else _NOTE_OLD_GENERIC


def _enrich_market_price(products: list[dict]) -> None:
    """用兔灵网（药品价格315网）补市场最低销售价；找不到就留空。"""
    for prod in products[:3]:
        if str(prod.get("price_market") or "").strip():
            continue
        generic = str(prod.get("generic_name") or "").strip()
        brand = str(prod.get("brand_name") or "").strip()
        manufacturer = str(prod.get("manufacturer") or "").strip()
        if not generic:
            continue
        query = f"{generic} {brand} {manufacturer} 兔灵 315jiage 价格".replace("  ", " ").strip()
        hits = ds_search(query, 5)
        if not hits:
            continue
        prompt = f"""从资料中找【{generic} {brand} {manufacturer}】在兔灵网（药品价格315网 315jiage.cn）的销售价格，必须对应到该厂家。
按规格汇总成一个字段，格式如：（5g/瓶：70元，10g/瓶：140元）。
只输出 JSON：{{"price_market":"（规格：价格，…）","price_date":"报价日期 YYYY-MM","source":"来源链接"}}
不要使用医保支付价，不要编造；资料没有明确价格或无法对应厂家就全部留空字符串。
资料：{hits}"""
        result = _call_llm(prompt, PriceResult, stage="price")
        if not result or not result.price_market:
            continue
        price = str(result.price_market).strip()
        date = str(result.price_date or "").strip()
        prod["price_market"] = f"{price}（兔灵{(' ' + date) if date else ''}）"
        if result.source:
            logger.info(f"🌐 兔灵价格: {generic} {price} {result.source}")


def _base_indications_for_generic(products: list[dict]) -> list[dict]:
    """仿制药行照抄原研那几条中国适应症（没有原研行就用第一行）。"""
    active = [p for p in products if p.get("origin_type") == "原研"] or products
    template = active[0]
    return [
        {
            "indication_short": i.get("indication_short", ""),
            "indication_full": i.get("indication_full", ""),
            "approval_country": "中国",
            "approval_date": i.get("approval_date", ""),
            "guidelines": i.get("guidelines", []),
        }
        for i in (template.get("indications") or [])
        if i.get("indication_short") and i.get("approval_country", "中国") == "中国"
    ]


MAX_GENERIC_ROWS = 3


def _add_generics_from_nmpa(products: list[dict], generic_name: str, existing_brands: set,
                            copy_indications: bool = True) -> dict:
    """按 NMPA「境内生产药品」的厂家建档，按批准年份从早到晚最多建 MAX_GENERIC_ROWS 家。

    官方数据只给「企业 + 批准文号 + 年份 + 剂型 + 规格（+ 商品名，有就带）」，
    其余字段（适应症、用法用量等）参考已有行，并在 data_note 里写「参考其他仿制药」，
    不装作这家企业自己有说明书。
    返回 {"added": 建了几行, "total": 境内共几家, "truncated": 是否被截断}
    """
    info = {"added": 0, "total": 0, "truncated": False}
    try:
        data = nmpa_source.list_domestic(
            # 多取几家：原研厂家也在境内列表里，会被 known_mfrs 跳过
            generic_name, max_details=MAX_GENERIC_ROWS + 4)
    except nmpa_source.NmpaError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("🌐 [NMPA] 境内仿制药查询失败 %s: %s", generic_name, exc)
        return info
    rows = (data or {}).get("rows") or []
    total = int((data or {}).get("total") or len(rows))
    info["total"] = total
    if not rows:
        return info

    def _pick_reference() -> tuple[dict, str]:
        """优先参考有说明书的仿制行；没有就参考原研；再没有就用第一行。"""
        with_pdf = [p for p in products
                    if p.get("origin_type") == "仿制" and (p.get("nhsa_pdf_url") or p.get("nhsa_ppt_url"))]
        if with_pdf:
            return with_pdf[0], "参考其他仿制药"
        originator = [p for p in products if p.get("origin_type") == "原研"]
        if originator:
            return originator[0], "参考原研"
        return products[0], "参考其他仿制药"

    reference, note = _pick_reference()
    ref_inds = [] if not copy_indications else [
        {
            "indication_short": i.get("indication_short", ""),
            "indication_full": i.get("indication_full", ""),
            "approval_country": "中国",
            "approval_date": i.get("approval_date", ""),
            "guidelines": i.get("guidelines", []),
        }
        for i in (reference.get("indications") or [])
        if i.get("indication_short") and i.get("approval_country", "中国") == "中国"
    ]
    known_mfrs = {normalize_manufacturer(p.get("manufacturer") or "") for p in products}
    known_regs = {str(p.get("_nmpa_reg_no") or "").strip() for p in products}
    known_brands = {str(p.get("brand_name") or "") for p in products} | set(existing_brands or set())
    for row in rows:
        if info["added"] >= MAX_GENERIC_ROWS:
            break
        reg_no = str(row.get("reg_no") or "").strip()
        if reg_no and reg_no in known_regs:
            # 同一条 NMPA 记录已经建过原研行，不能再当仿制药建第二行
            continue
        if "原料药" in str(row.get("dosage_form") or ""):
            continue
        mfr = normalize_manufacturer(str(row.get("manufacturer") or ""))
        if mfr in known_mfrs:
            continue
        if _judge_origin_by_reg(str(row.get("reg_category") or "")) in ("原研", "改良型新药"):
            continue
        row_generic = str(row.get("product_name") or "").strip() or generic_name
        brand = _clean_brand_name(str(row.get("brand_name") or ""))
        if brand and brand in known_brands:
            logger.info("🌐 [NMPA] 同商品名产品已存在，跳过仿制建档: %s / %s",
                        row_generic, brand)
            continue
        if brand and (not _is_plausible_brand(brand) or not _is_chinese_brand(brand)):
            brand = ""
        year = row.get("year")
        date = f"{year}年" if isinstance(year, int) and 1950 <= year <= 2100 else ""
        products.append({
            "generic_name": row_generic,
            "brand_name": brand,
            "manufacturer": mfr,
            "origin_type": "仿制",
            "origin_region": _judge_origin_region("", "", mfr),
            "china_approval_date": date,
            "dosage_form": str(row.get("dosage_form") or "") or reference.get("dosage_form", ""),
            "specification": str(row.get("specification") or ""),
            "indications": [dict(i) for i in ref_inds],
            "nhsa_pdf_url": "",
            "nhsa_ppt_url": "",
            # NMPA 官方建档的行：后面 _enrich_official 不能再拿通用名去覆盖厂家/原研类型
            "_from_nmpa": True,
            "_nmpa_reg_no": reg_no,
            # 只有真的照抄了适应症才标「参考原研/参考其他仿制药」；
            # 老药线没抄（copy_indications=False）就不标，免得挂在上市时间下面误导
            "data_note": note if (copy_indications and ref_inds) else "",
        })
        known_brands.add(brand)
        known_mfrs.add(mfr)
        if reg_no:
            known_regs.add(reg_no)
        info["added"] += 1
        logger.info("🌐 [NMPA] 建档仿制药: %s / %s / %s / %s（%s）",
                    row_generic, brand or "商品名待补", mfr, date or "年份未知", note)
    info["truncated"] = total > info["added"] and total > MAX_GENERIC_ROWS
    if info["truncated"]:
        logger.info("🌐 [NMPA] %s 仿制药共 %d 家，本次只建 %d 行", generic_name, total, info["added"])
    return info


def _add_latest_generics(products: list[dict], generic_name: str, cutoff: str, existing_brands: set) -> dict:
    """补仿制药：先按 NMPA 境内厂家建档，一家都建不出来才退回网搜。"""
    empty = {"added": 0, "total": 0, "truncated": False}
    if not products or not generic_name:
        return empty
    info = _add_generics_from_nmpa(products, generic_name, existing_brands)
    if info["added"]:
        return info
    hits = ds_search(f"{generic_name} 最新获批 仿制药 生物类似药 NMPA {cutoff}", 5)
    if not hits:
        return info
    prompt = f"""从资料里提取【{generic_name}】在 {cutoff} 之后新获批的仿制药/生物类似药。
    只输出 JSON：{{"generics":[{{"brand_name":"商品名","manufacturer":"厂家","approval_date":"YYYY-MM"}}]}}
    只输出资料中明确出现的；没有就返回空数组 []。
    资料：{hits}"""
    result = _call_llm(prompt, GenericsResult, stage="web")
    if not result or not result.generics:
        return info
    base_inds = _base_indications_for_generic(products)
    if not base_inds:
        return info
    template = ([p for p in products if p.get("origin_type") == "原研"] or products)[0]
    added = 0
    for item in result.generics:
        if added >= 2:
            break
        brand = _clean_brand_name(item.brand_name or "")
        mfr = normalize_manufacturer(item.manufacturer or "")
        date = _validate_date(item.approval_date or "")
        if not brand or not mfr or not date:
            continue
        if _ym(date) < cutoff:
            continue
        if brand in existing_brands or any(brand == p.get("brand_name") for p in products):
            continue
        if not _is_chinese_brand(brand) or not _is_plausible_brand(brand):
            continue
        if not _brand_matches_generic(generic_name, brand):
            continue
        products.append({
            "generic_name": generic_name,
            "brand_name": brand,
            "manufacturer": mfr,
            "origin_type": "仿制",
            "origin_region": _judge_origin_region("", "", mfr),
            "china_approval_date": date,
            "dosage_form": template.get("dosage_form", "注射剂"),
            "specification": "",
            "indications": [dict(i) for i in base_inds],
            "nhsa_pdf_url": "",
            "nhsa_ppt_url": "",
        })
        existing_brands.add(brand)
        added += 1
        logger.info(f"🌐 新增仿制药: {generic_name} / {brand} / {mfr} / {date}")
    info["added"] = added
    info["truncated"] = False
    return info


def _drug_name_variants(prod: dict) -> list[str]:
    """本药在资料里可能出现的样子：商品名、通用名、去掉剂型的通用名。"""
    names: list[str] = []
    for value in (prod.get("brand_name"), prod.get("generic_name")):
        text = re.sub(r"[®™\s]", "", str(value or ""))
        if len(text) >= 2:
            names.append(text)
    generic = re.sub(r"[®™\s]", "", str(prod.get("generic_name") or ""))
    if generic:
        core = nmpa_source._core(generic)
        if len(core) >= 2:
            names.append(core)
    return list(dict.fromkeys(names))


def _hits_about_drug(prod: dict, hits: list[dict] | None) -> list[dict]:
    """只留「真的提到本药」的资料条；不然会拿别的药（如 ABILIFY）的适应症。"""
    names = _drug_name_variants(prod)
    if not names:
        return []
    kept = []
    for hit in hits or []:
        text = f"{hit.get('title') or ''} {hit.get('content') or ''}"
        if any(name in text for name in names):
            kept.append(hit)
    return kept


def _hits_pair(hits: list[dict] | None, left: str, right: str) -> bool:
    """同一段资料里同时出现「商品名」和「厂家」，才算这俩是一对。"""
    a, b = str(left or "").strip(), str(right or "").strip()
    if not a or not b:
        return False
    for hit in hits or []:
        text = f"{hit.get('title') or ''} {hit.get('content') or ''}"
        if a in text and b in text:
            return True
    return False


def _hits_contain(hits: list[dict] | None, needle: str) -> bool:
    """needle（病名 / 年份）必须真的出现在资料原文里，否则当编造。"""
    text_needle = str(needle or "").strip()
    if not text_needle:
        return False
    return any(text_needle in f"{h.get('title') or ''} {h.get('content') or ''}" for h in hits or [])


def _apply_overseas_indications(prod: dict, web_ov, hits_ov: list[dict],
                                existing_china_inds, brand: str) -> None:
    """把大模型抽的「国外获批适应症」写进产品行，但每条都要有原文依据。

    踩过的坑：搜「爱博新 FDA获批」时资料里混进了 ABILIFY（阿立哌唑）的 FDA 文件，
    大模型把阿立哌唑的五条美国适应症全抄进哌柏西利。所以这里逐条验证据：
    病名必须在「提到本药」的原文里出现过，日期也必须在原文里出现，否则不要。
    """
    if not web_ov or not getattr(web_ov, "overseas_indications", None):
        return
    china_texts = "".join(
        str(i.get("indication_full") or "") + str(i.get("indication_short") or "")
        for i in prod.get("indications") or []
        if i.get("approval_country", "中国") == "中国"
    )
    existing_keys = _disease_canonical_keys(china_texts)
    for short_name in existing_china_inds or []:
        existing_keys |= _disease_canonical_keys(str(short_name))
    for ov in web_ov.overseas_indications:
        raw_short = str(ov.get("indication_short") or "").strip()
        if not _hits_contain(hits_ov, raw_short):
            logger.info("🌐 [FDA] 丢掉没有原文依据的海外适应症: %s / %s",
                        prod.get("brand_name") or prod.get("generic_name"), raw_short)
            continue
        ov_short = _normalize_disease_with_dict(raw_short)
        # 海外行允许英文商品名；没有就回退到产品已有品牌
        ov_brand = _clean_brand_name(ov.get("brand_name") or (prod.get("brand_name") or ""))
        if not ov_brand:
            continue
        ov_keys = _disease_canonical_keys(raw_short)
        if ov_keys and ov_keys & existing_keys:
            logger.info("🌐 [FDA] 略过中国已覆盖的海外适应症: %s / %s",
                        prod.get("brand_name") or prod.get("generic_name"), raw_short)
            continue
        if ov_short in existing_china_inds:
            continue
        # 海外“过敏性哮喘”不能在中国已有哮喘适应症时额外造细分
        if "哮喘" in ov_short and any(
            "哮喘" in i.get("indication_short", "")
            for i in prod["indications"]
            if i.get("approval_country", "中国") == "中国"
        ):
            continue
        if any(ov_short == i["indication_short"] for i in prod["indications"]):
            continue
        ov_date = _validate_date(ov.get("approval_date", ""))
        if ov_date and not _hits_contain(hits_ov, ov_date[:4]):
            ov_date = ""  # 日期在本药资料里找不到，宁可留空
        if not ov_date:
            query_ov_time = f"{brand} {ov_short} FDA 获批时间"
            ov_time_hits = _hits_about_drug(prod, ds_search(query_ov_time, max_results=3))
            if ov_time_hits:
                prompt_ov_time = f"""从资料提取【{brand}】针对【{ov_short}】的 FDA 获批时间。只输出JSON：{{"date": "YYYY-MM"}}。资料：{ov_time_hits}"""
                class OVTimeResult(BaseModel): date: str | None = ""
                ov_time_res = _call_llm(prompt_ov_time, OVTimeResult, stage="web")
                if ov_time_res and ov_time_res.date:
                    m = re.search(r'(\d{4})\D{0,3}(\d{1,2})', str(ov_time_res.date))
                    if m and _hits_contain(ov_time_hits, m.group(1)):
                        ov_date = f"{m.group(1)}-{int(m.group(2)):02d}"

        prod["indications"].append({
            "indication_short": ov_short, "indication_full": ov_short,
            "brand_name": ov_brand,
            "approval_country": ov.get("country", "美国"), "approval_date": ov_date,
            "dosage_full": "", "guidelines": []
        })


def _indication_set(indications) -> tuple:
    """把一组适应症压成可比较的集合（去空格/标点），用来判「和原研一模一样」。"""
    values = set()
    for ind in indications or []:
        text = re.sub(r"[\s，,。；;：:、（）()]", "",
                      str(ind.get("indication_full") or ind.get("indication_short") or ""))
        if text:
            values.add(text)
    return tuple(sorted(values))


def _indication_name_set(indications) -> tuple:
    """按「病名」比较（转移性乳腺癌/早期乳腺癌/转移性胃癌）：不同说明书排版下 ● 数量不同，
    但病名集合一样就算适应症一致。"""
    values = set()
    for ind in indications or []:
        name = str(ind.get("indication_short") or ind.get("_manual_title") or "").strip()
        name = re.sub(r"\s+", "", name)
        if name:
            values.add(name)
    return tuple(sorted(values))


def _enrich_generic_manuals(products: list[dict]) -> None:
    """仿制药的说明书 + 适应症：

    - 有自己说明书（官网/目录集）就挂自己的链接；没有就不挂（**绝不挂原研的**）；
    - 适应症和原研一致的，保留仿制自己的真实适应症，只加备注；
    - 没有自己说明书的，不假设「和原研一致」，留空并标记待核实。
    """
    originator = next((p for p in products
                       if p.get("origin_type") == "原研" and p.get("indications")), None)
    originator_set = _indication_set(originator.get("indications")) if originator else ()
    originator_names = _indication_name_set(originator.get("indications")) if originator else ()
    for prod in products:
        if prod.get("origin_type") != "仿制":
            continue
        generic = str(prod.get("generic_name") or "").strip()
        manufacturer = str(prod.get("manufacturer") or "").strip()
        # 没有自己的说明书 → 去目录集/CDE 找；找到才有链接，没有就不挂
        if not str(prod.get("manual_url") or "").strip() and generic:
            try:
                found = cde_source.fetch_manual_link(generic, manufacturer) or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("📘 [CDE] %s 说明书查询异常: %s", generic, exc)
                found = {}
            if found:
                prod["manual_url"] = found.get("pdf_rel") or found.get("detail_url", "")
                prod["manual_source"] = "cde"
                local_path = str(found.get("local_path") or "")
                if local_path and os.path.isfile(local_path) and not prod.get("indications"):
                    try:
                        with open(local_path, "rb") as handle:
                            parsed = extract_indications_from_manual_pdf(handle.read())
                    except Exception:  # noqa: BLE001
                        parsed = []
                    if parsed:
                        prod["indications"] = [
                            {"indication_short": item["indication_short"],
                             "indication_full": item["indication_full"],
                             "_manual_title": str(item.get("_manual_title") or ""),
                             "approval_country": "中国", "approval_date": ""}
                            for item in parsed
                        ]
        own = prod.get("indications") or []
        same_as_originator = bool(originator) and (
            not own
            or _indication_set(own) == originator_set
            or _indication_name_set(own) == originator_names
        )
        if same_as_originator:
            note = str(prod.get("data_note") or "").strip()
            if own:
                prod["data_note"] = note or "与原研药一致"
                logger.info("📄 [老药线] %s / %s 适应症与原研一致，保留真实适应症",
                            generic, manufacturer or prod.get("brand_name") or "")
            else:
                prod["data_note"] = note or "未找到说明书，适应症待核实"
                logger.info("📄 [老药线] %s / %s 没找到说明书，不假设与原研一致",
                            generic, manufacturer or prod.get("brand_name") or "")


def _fill_legacy_listing_date(products: list[dict]) -> None:
    """原研行上市时间：《中国上市药品目录集》优先，其次网搜（必须带来源）。"""
    originator = next((p for p in products if p.get("origin_type") == "原研"), None)
    if not originator or str(originator.get("china_approval_date") or "").strip():
        return
    generic = str(originator.get("generic_name") or "").strip()
    brand = str(originator.get("brand_name") or "").strip()
    try:
        catalog = catalog_source.lookup(generic, brand) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("📗 [目录集] %s 查询异常: %s", generic, exc)
        catalog = {}
    approve_date = str(catalog.get("approve_date") or "")
    if approve_date:
        originator["china_approval_date"] = f"不晚于{approve_date[:4]}年"
        return
    date, _source = _lookup_listing_date(generic, brand)
    if date:
        originator["china_approval_date"] = date
        originator["data_note"] = _NOTE_LISTING_APPROX
        logger.info("📄 [老药线] 原研上市时间（网搜）: %s %s", generic, date)


def _fill_from_dxy_list(products: list[dict]) -> None:
    """老药原研：用丁香搜索结果列表补商品名/厂家/规格（只补空，不覆盖）。"""
    originators = [p for p in products if p.get("origin_type") == "原研"]
    for prod in originators:
        generic = str(prod.get("generic_name") or "").strip()
        if not generic:
            continue
        if (str(prod.get("brand_name") or "").strip()
                and str(prod.get("manufacturer") or "").strip()
                and str(prod.get("specification") or "").strip()):
            continue
        try:
            candidates = dxy_source.search_candidates(
                generic, str(prod.get("manufacturer") or "")
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("💊 [丁香列表] %s 查询失败: %s", generic, exc)
            continue
        if not candidates:
            continue
        mfr = normalize_manufacturer(str(prod.get("manufacturer") or ""))
        chosen = None
        for cand in candidates:
            cand_generic = str(cand.get("generic_name") or cand.get("title") or "")
            if not _same_generic(generic, cand_generic):
                continue
            cand_mfr = normalize_manufacturer(str(cand.get("manufacturer") or ""))
            if not mfr or (cand_mfr and _same_company(mfr, cand_mfr)):
                chosen = cand
                break
        if chosen is None:
            matched = [
                c for c in candidates
                if _same_generic(generic, str(c.get("generic_name") or ""))
            ]
            if len(matched) == 1:
                chosen = matched[0]
        if not chosen:
            continue
        brand = _clean_brand_name(str(chosen.get("brand_name") or ""))
        brand_mfr = str(prod.get("manufacturer") or chosen.get("manufacturer") or "")
        if (not prod.get("brand_name") and brand and _is_chinese_brand(brand)
                and not _brand_is_manufacturer_like(brand, brand_mfr)):
            prod["brand_name"] = brand
        if not prod.get("manufacturer") and chosen.get("manufacturer"):
            prod["manufacturer"] = normalize_manufacturer(str(chosen["manufacturer"]))
        if not prod.get("specification") and chosen.get("specification"):
            prod["specification"] = str(chosen["specification"])
        logger.info("💊 [丁香列表] %s 补原研: 商品名=%s / 厂家=%s / 规格=%s",
                    generic, prod.get("brand_name") or "-",
                    prod.get("manufacturer") or "-", prod.get("specification") or "-")


def _fill_manual_from_pdf(products: list[dict]) -> int:
    """老药线：逐行拿厂家官网说明书，解析出适应症/用法用量/商品名。

    解析不到的字段就留空（用户口径：先空着，之后再看要不要补）。
    """
    budget = _VENDOR_MAX_PER_QUERY
    filled = 0
    for prod in products:
        if budget <= 0:
            break
        if str(prod.get("manual_url") or "").strip():
            continue
        url, identity, pdf = _fetch_vendor_manual(prod)
        if not url or not pdf:
            continue
        budget -= 1
        filled += 1
        prod["manual_url"] = url
        prod["manual_source"] = "vendor"
        if not str(prod.get("brand_name") or "").strip() and identity.get("brand"):
            prod["brand_name"] = _clean_brand_name(identity["brand"]) or ""
        if not str(prod.get("manufacturer") or "").strip() and identity.get("company"):
            prod["manufacturer"] = normalize_manufacturer(identity["company"])
        indications = extract_indications_from_manual_pdf(pdf)
        if not indications:
            logger.info("📄 [官网说明书] %s 没解析出适应症，留空", prod.get("generic_name"))
            continue
        dosage = extract_dosage_from_manual_pdf(pdf)
        prod["indications"] = [
            {
                "indication_short": item["indication_short"],
                "indication_full": item["indication_full"],
                # 「早期乳腺癌：」这种标题单独存：归一化时临时拼回去，展示时不带前缀
                "_manual_title": str(item.get("_manual_title") or ""),
                "approval_country": "中国",
                "approval_date": "",
                "dosage_full": dosage,
            }
            for item in indications
        ]
        logger.info("📄 [官网说明书] %s 解析出 %d 条适应症", prod.get("generic_name"), len(indications))
    return filled


def _has_valid_indications(prod: dict) -> bool:
    return any(
        str(ind.get("indication_short") or ind.get("indication_full") or "").strip()
        for ind in (prod.get("indications") or [])
    )


def _has_product_dosage(prod: dict) -> bool:
    return any(
        str(ind.get("dosage_full") or ind.get("dosage") or "").strip()
        for ind in (prod.get("indications") or [])
    )


def _material_is_complete(prod: dict) -> bool:
    """医保局 PDF/PPT 的「完整档」：商品名、上市时间、适应症、用法用量都有。"""
    return bool(
        str(prod.get("brand_name") or "").strip()
        and str(prod.get("china_approval_date") or "").strip()
        and _has_valid_indications(prod)
        and _has_product_dosage(prod)
    )


def _set_product_dosage(prod: dict, usage: str) -> None:
    usage = str(usage or "").strip()
    if not usage:
        return
    for ind in (prod.get("indications") or []):
        if not str(ind.get("dosage_full") or ind.get("dosage") or "").strip():
            ind["dosage_full"] = usage


def _merge_indications_from_text(prod: dict, text: str, usage: str = "") -> None:
    """只补缺失的适应症/用法用量，不覆盖已有值。"""
    names = _parse_indications_from_text(text or "")
    existing = {
        str(ind.get("indication_short") or "").strip()
        for ind in (prod.get("indications") or [])
        if str(ind.get("indication_short") or "").strip()
    }
    for name in names:
        if name in existing:
            continue
        existing.add(name)
        prod.setdefault("indications", []).append({
            "indication_short": name,
            "indication_full": name,
            "approval_country": "中国",
            "approval_date": "",
            "dosage_full": str(usage or "").strip(),
        })
    _set_product_dosage(prod, usage)


def _merge_baike_indications(prod: dict, indications: list) -> None:
    """百科是适应症的最后兜底：先按病名切分，切不出来时保留原句并抽短名。"""
    texts = [str(item).strip() for item in (indications or []) if str(item).strip()]
    if not texts or _has_valid_indications(prod):
        return
    _merge_indications_from_text(prod, "；".join(texts))
    if _has_valid_indications(prod):
        return
    for text in texts:
        short = disease_short_from_full(text)
        if not short or not is_complete_indication_text(short):
            continue
        prod.setdefault("indications", []).append({
            "indication_short": short,
            "indication_full": text,
            "approval_country": "中国",
            "approval_date": "",
        })
        return


def _supplement_public_sources(products: list[dict]) -> int:
    """说明书补充链：CDE → 用药助手 → 医学百科 → 百度百科（适应症最后兜底）；39 不参与适应症。

    只给没有医保局材料或材料不完整的行补；完整档带 _skip_manual，不进来。
    已有字段不覆盖，只补空；适应症顺序是 CDE 说明书 → 丁香用药助手 → 医学百科 → 百度百科。
    """
    filled = 0
    for prod in products or []:
        if prod.get("_skip_manual"):
            continue
        generic = str(prod.get("generic_name") or "").strip()
        if not generic:
            continue
        manufacturer = str(prod.get("manufacturer") or "").strip()
        brand = str(prod.get("brand_name") or "").strip()
        full_name = generic
        before = (bool(_has_valid_indications(prod)), bool(_has_product_dosage(prod)))

        # 1) CDE 说明书（官网说明书已找到时不再查 CDE）
        if not str(prod.get("manual_url") or "").strip():
            try:
                found = cde_source.fetch_manual_link(generic, manufacturer) or {}
            except Exception as exc:  # noqa: BLE001
                logger.warning("📘 [CDE补充] %s 查询异常: %s", generic, exc)
                found = {}
            if found:
                prod["manual_url"] = found.get("pdf_rel") or found.get("detail_url", "")
                prod["manual_source"] = "cde"
                local_path = str(found.get("local_path") or "")
                if local_path and os.path.isfile(local_path):
                    try:
                        with open(local_path, "rb") as handle:
                            pdf = handle.read()
                        if not _has_valid_indications(prod):
                            parsed = extract_indications_from_manual_pdf(pdf)
                            if parsed:
                                prod["indications"] = [
                                    {
                                        "indication_short": item["indication_short"],
                                        "indication_full": item["indication_full"],
                                        "_manual_title": str(item.get("_manual_title") or ""),
                                        "approval_country": "中国",
                                        "approval_date": "",
                                    }
                                    for item in parsed
                                ]
                        if not _has_product_dosage(prod):
                            _set_product_dosage(prod, extract_dosage_from_manual_pdf(pdf))
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("📘 [CDE补充] %s 解析失败: %s", generic, exc)
        if _material_is_complete(prod):
            continue

        # 2) 用药助手
        try:
            hit = _dxy_search_leaflet(prod)
            if hit:
                _fill_brand_from_dxy_hit(prod, hit)
            info = dxy_source.fetch(hit["url"]) if hit else None
            if info:
                _merge_indications_from_text(
                    prod, str(info.get("indications") or ""), str(info.get("usage") or ""),
                )
                if not str(prod.get("manufacturer") or "").strip() and info.get("manufacturer"):
                    prod["manufacturer"] = normalize_manufacturer(str(info.get("manufacturer") or ""))
        except Exception as exc:  # noqa: BLE001
            logger.warning("💊 [用药助手补充] %s 失败: %s", generic, exc)
        if _material_is_complete(prod):
            continue

        # 3) 医学百科
        try:
            yixue = yixue_source.fetch_drug(generic, brand=brand)
            if yixue:
                if not str(prod.get("brand_name") or "").strip() and yixue.get("brand_cn"):
                    prod["brand_name"] = _clean_web_brand(str(yixue.get("brand_cn") or ""), generic)
                if not _has_valid_indications(prod) and yixue.get("indications"):
                    _merge_indications_from_text(
                        prod,
                        "；".join(str(name) for name in yixue.get("indications") or []),
                        str(yixue.get("usage") or ""),
                    )
                    logger.info("📚 [医学百科] 补适应症: %s -> %d 条",
                                generic, len(prod.get("indications") or []))
        except Exception as exc:  # noqa: BLE001
            logger.warning("📚 [医学百科补充] %s 失败: %s", generic, exc)
        if _material_is_complete(prod):
            continue

        # 4) 百度百科
        try:
            names = ([brand] if brand else []) + _baike_name_variants(full_name)
            for variant in dict.fromkeys(names):
                found = baike_source.fetch_drug(variant)
                if not found:
                    continue
                if not str(prod.get("brand_name") or "").strip() and found.get("brand_cn"):
                    prod["brand_name"] = _clean_web_brand(str(found.get("brand_cn") or ""), generic)
                if not str(prod.get("china_approval_date") or "").strip() and found.get("china_approval_date"):
                    prod["china_approval_date"] = _validate_web_date(str(found.get("china_approval_date") or ""))
                # 适应症最后兜底：CDE / 丁香都没有时才用百科。
                if not _has_valid_indications(prod) and found.get("indications"):
                    _merge_baike_indications(prod, found.get("indications") or [])
                    logger.info("🌐 [百科兜底] 补适应症: %s / %s -> %d 条",
                                generic, variant, len(prod.get("indications") or []))
                break
        except Exception as exc:  # noqa: BLE001
            logger.warning("🌐 [百科补充] %s 失败: %s", generic, exc)
        if _material_is_complete(prod):
            continue

        # 5) 39 药品通
        try:
            ypk = ypk39_source.fetch(brand) if brand else None
            if not ypk:
                ypk = ypk39_source.fetch(full_name)
            if ypk:
                row_mfr = str(prod.get("manufacturer") or "").strip()
                ypk_mfr = str(ypk.get("manufacturer") or "").strip()
                if not row_mfr and ypk_mfr:
                    prod["manufacturer"] = normalize_manufacturer(str(ypk.get("manufacturer") or ""))
                    row_mfr = str(prod.get("manufacturer") or "").strip()
                mfr_ok = bool(
                    not row_mfr
                    or (ypk_mfr and _same_company(row_mfr, ypk_mfr))
                )
                if not str(prod.get("brand_name") or "").strip() and ypk.get("title") and mfr_ok:
                    guess = _brand_from_drug_title(str(ypk.get("title") or ""), generic)
                    if not guess:
                        guess = _clean_web_brand(str(ypk.get("title") or ""), generic)
                    if guess and not _brand_is_manufacturer_like(guess, row_mfr):
                        prod["brand_name"] = guess
                # 39 只补厂家/商品名等，不提供说明书链接，也不参与适应症解析。
        except Exception as exc:  # noqa: BLE001
            logger.warning("💊 [39补充] %s 失败: %s", generic, exc)

        after = (bool(_has_valid_indications(prod)), bool(_has_product_dosage(prod)))
        if after != before:
            filled += 1
    return filled


def _lookup_nmpa(name: str) -> tuple[dict, str]:
    """查 NMPA：先按原名，查不到再用「编码层归一」的名字试一次。

    只换搜索词，不改最终显示名（显示名用 NMPA 返回的官方产品名）。
    返回 (结果, 实际用的查询名)。
    """
    tried = str(name or "").strip()
    try:
        hit = nmpa_source.lookup(tried) or {}
    except nmpa_source.NmpaError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("🏛️ [NMPA] %s 查询失败: %s", tried, exc)
        hit = {}
    if hit.get("found"):
        return hit, tried
    alt = variant_normalized_name(tried)
    if alt != tried:
        logger.info("🏛️ [NMPA] %s 没查到，用归一化名 %s 再试一次", tried, alt)
        try:
            hit = nmpa_source.lookup(alt) or {}
        except nmpa_source.NmpaError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("🏛️ [NMPA] %s 查询失败: %s", alt, exc)
            hit = {}
        if hit.get("found"):
            return hit, alt
    return hit or {}, tried


def _old_drug_year(nmpa: dict, products: list[dict]) -> int:
    years = []
    reg_no = str((nmpa or {}).get("reg_no") or "")
    if reg_no:
        year = nmpa_source._reg_year(reg_no)
        if year:
            years.append(year)
    for prod in products or []:
        m = re.search(r"(\d{4})", str(prod.get("china_approval_date") or ""))
        if m:
            years.append(int(m.group(1)))
    return min(years) if years else 0


def _apply_old_drug_rule(products: list[dict], nmpa: dict, domestic_total: int) -> bool:
    """同时满足：无 PDF/PPT（调用方保证）+ 注册年份 < 2018 + 境内厂家 ≥ 10。"""
    if int(domestic_total or 0) < 10:
        return False
    earliest = _old_drug_year(nmpa, products)
    if not earliest or earliest >= 2018:
        return False
    domestic = [
        p for p in products
        if p.get("origin_type") not in ("原研", "改良型新药") and p.get("_from_nmpa")
    ]
    domestic.sort(key=lambda p: (
        re.search(r"(\d{4})", str(p.get("china_approval_date") or "")).group(1)
        if re.search(r"(\d{4})", str(p.get("china_approval_date") or "")) else "9999",
        str(p.get("manufacturer") or ""),
    ))
    keep = {id(p) for p in domestic[:3]}
    kept = [
        p for p in products
        if not (
            p.get("origin_type") not in ("原研", "改良型新药")
            and p.get("_from_nmpa")
        )
        or id(p) in keep
    ]
    products[:] = kept
    for prod in products:
        note = str(prod.get("data_note") or "").strip()
        if _NOTE_OLD_DRUG not in note:
            prod["data_note"] = f"{note}；{_NOTE_OLD_DRUG}" if note else _NOTE_OLD_DRUG
    logger.info("📄 [老药线] 最早注册年份 %s、境内 %s 家、无 PDF/PPT → 老药标签，境内保留 3 家",
                earliest, domestic_total)
    return True


def _fetch_legacy_drug(drug_name: str, emit=None, normalize: bool = True) -> dict:
    """没有医保局申报材料的老药：NMPA 建档 → 官网说明书 → 解析 → 其余留空。

    建档：境外那条 = 进口原研；境内按厂家去重（最多 MAX_GENERIC_ROWS 家）= 国产仿制。
    适应症/用法用量只从厂家官网说明书里取；取不到就空着，不退回网搜/百科。
    """
    generic_name = str(drug_name or "").strip()
    emit = emit or (lambda p, s: None)
    products: list[dict] = []
    nmpa, name_used = _lookup_nmpa(generic_name)
    if nmpa.get("found"):
        scope = str(nmpa.get("scope") or "")
        reg_type = _judge_origin_by_reg(str(nmpa.get("reg_category") or ""))
        # 持有人常写成「————」，归一后为空时退回生产厂商
        manufacturer = _nmpa_origin_company(nmpa)
        products.append({
            # 显示名用官方产品名（不同写法由官方数据纠正，不靠我们猜）
            "generic_name": str(nmpa.get("product_name") or "").strip() or generic_name,
            "brand_name": _clean_brand_name(str(nmpa.get("brand_name") or "")),
            "manufacturer": manufacturer,
            "origin_type": (
                "原研" if scope == "境外生产药品"
                else ("改良型新药" if reg_type == "改良型新药" else "")
            ),
            "origin_region": "进口" if scope == "境外生产药品" else ("国产" if scope else ""),
            "china_approval_date": "",
            "dosage_form": str(nmpa.get("dosage_form") or ""),
            "specification": str(nmpa.get("specification") or ""),
            "indications": [],
            "nhsa_pdf_url": "",
            "nhsa_ppt_url": "",
            "_from_nmpa": True,
            "_nmpa_reg_no": str(nmpa.get("reg_no") or ""),
        })
        generic_name = products[0]["generic_name"]
    if not products:
        products.append({
            "generic_name": generic_name, "brand_name": "", "manufacturer": "",
            "origin_type": "", "origin_region": "", "china_approval_date": "",
            "dosage_form": "", "specification": "", "indications": [],
            "nhsa_pdf_url": "", "nhsa_ppt_url": "",
        })
    emit(82, "NMPA 建档（境内厂家）")
    info = _add_generics_from_nmpa(products, generic_name, set(), copy_indications=False)
    _infer_origin_types(products)
    _apply_nmpa_origin_preliminary(products, generic_name)
    emit(86, "查官网说明书")
    _fill_manual_from_pdf(products)
    emit(86, "补充说明书（CDE/用药助手/医学百科/百科/39）")
    _supplement_public_sources(products)
    emit(86, "补原研商品名/厂家/规格（丁香列表）")
    _fill_from_dxy_list(products)
    emit(87, "补原研商品名（网搜）")
    _fill_brand_from_metadata([p for p in products if p.get("origin_type") == "原研"])
    # 仿制：有自己说明书就挂自己的；与原研一致时保留真实适应症、只加备注
    _enrich_generic_manuals(products)
    # 原研的上市时间：目录集优先，其次网搜（带来源），都没有就留空
    emit(87, "补原研上市时间")
    _fill_legacy_listing_date(products)
    # 老药缺失的适应症获批时间：网搜 + think（只补空，不补说明书链接/用法用量）
    emit(88, "补适应症获批时间")
    _fill_missing_approval_dates(products)
    # 简称=大类 / 分型=具体病名 还是交给 think 模型（铁律：代码里不写死映射）
    _regex_short_cleanup(products)
    if normalize and INDICATION_MODE == "llm" and any(p.get("indications") for p in products):
        # 归一化时临时把「病名：」前缀拼回全文（展示时不带），否则模型看不出是早期还是转移性
        restored = []
        for prod in products:
            for ind in prod.get("indications") or []:
                title = str(ind.get("_manual_title") or "").strip()
                if title and not str(ind.get("indication_full") or "").startswith(title):
                    restored.append((ind, ind["indication_full"]))
                    ind["indication_full"] = f"{title}：{ind['indication_full']}"
        try:
            stats = indication_llm.normalize_products(
                products, model=LLM_INDICATION_MODEL,
                thinking=LLM_INDICATION_THINKING, only_missing=True)
            if stats.get("updated"):
                logger.info("📄 [老药线] 简称/分型归一 %d 条", stats["updated"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("📄 [老药线] 简称/分型归一失败: %s", exc)
        finally:
            for ind, original in restored:
                ind["indication_full"] = original
    _merge_duplicate_products(products)
    _normalize_indication_outputs(products)
    old_drug = _apply_old_drug_rule(products, nmpa, int(info.get("total") or 0))
    if old_drug:
        info["added"] = max(0, len([
            p for p in products
            if p.get("_from_nmpa") and p.get("origin_type") not in ("原研", "改良型新药")
        ]))
        info["truncated"] = True
    logger.info("📄 %s 老药线建档完成：%d 行（仿制药共 %d 家）",
                generic_name, len(products), info["total"])
    return {
        "generic_name": generic_name, "drug_type": "生物药/化学药",
        "products": products[:MAX_PRODUCTS],
        "generics_total": int(info.get("total") or 0),
        "generics_added": int(info.get("added") or 0),
        "generics_truncated": bool(info.get("truncated")),
        # 用了归一化名去查（原名查不到）才带上，前端显示给用户看
        "query_name_used": name_used if name_used != str(drug_name or "").strip() else "",
        "fetch_time": datetime.now().strftime("%Y-%m-%d"),
    }


_VARIANT_SUFFIX_RE = re.compile(r"(?:[α-ωΑ-Ω]+)?-\d+[A-Za-z]?")


def _variant_query_names(drug_name: str, nmpa: dict | None) -> list[str]:
    """基础名同时命中 -2a/-2b 等多个亚型时，拆成多个查询名。

    只有“查询名是基础名、NMPA 产品名多出 -数字+字母 后缀”才拆；
    奥马珠单抗α 这种单纯希腊字母后缀仍按同一药处理。
    """
    product_name = str((nmpa or {}).get("product_name") or "").strip()
    base = nmpa_source._core(drug_name)
    core = nmpa_source._core(product_name)
    if (
        not base
        or not core
        or core == base
        or not core.startswith(base)
        or not _VARIANT_SUFFIX_RE.fullmatch(core[len(base):])
    ):
        return [drug_name]
    names: list[str] = []
    for candidate in nmpa_source.lookup_variants(drug_name) or []:
        name = str(candidate.get("product_name") or "").strip()
        variant = nmpa_source._core(name) or name
        if variant and variant not in names:
            names.append(variant)
    return names if len(names) > 1 else [drug_name]


def _combine_variant_results(base_name: str, parts: list[dict]) -> dict:
    products: list[dict] = []
    generics_total = 0
    generics_added = 0
    generics_truncated = False
    query_name_used = ""
    for part in parts:
        products.extend(part.get("products") or [])
        generics_total += int(part.get("generics_total") or 0)
        generics_added += int(part.get("generics_added") or 0)
        generics_truncated = generics_truncated or bool(part.get("generics_truncated"))
        if not query_name_used:
            query_name_used = str(part.get("query_name_used") or "")
    _merge_duplicate_products(products)
    return {
        "generic_name": base_name,
        "drug_type": "生物药/化学药",
        "products": products[:MAX_PRODUCTS],
        "generics_total": generics_total,
        "generics_added": generics_added,
        "generics_truncated": generics_truncated,
        "query_name_used": query_name_used,
        "fetch_time": datetime.now().strftime("%Y-%m-%d"),
    }


def _fetch_new_drug_impl(
    drug_name: str,
    progress_callback=None,
    known_indications: list[dict] | None = None,
    _allow_variant_expansion: bool = True,
) -> dict:
    emit = lambda p, s: progress_callback(p, s) if progress_callback else None

    # 药名按原样用；只有原名在医保局/NMPA 查不到时，才用「编码层归一」的名字再试
    drug_name = str(drug_name or "").strip()

    # NMPA 是第一步：先拿官方商品名/持有人/剂型/规格，后面所有来源都围绕它校正
    emit(5, "NMPA 查询")
    first_nmpa, _ = _lookup_nmpa(drug_name)
    if cde_source.browser_error():
        raise RuntimeError(cde_source.browser_error())

    if _allow_variant_expansion:
        variant_names = _variant_query_names(drug_name, first_nmpa)
        if len(variant_names) > 1:
            emit(5, f"NMPA 识别到 {len(variant_names)} 个亚型，分别建档")
            parts = [
                _fetch_new_drug_impl(
                    variant_name,
                    progress_callback,
                    known_indications,
                    _allow_variant_expansion=False,
                )
                for variant_name in variant_names
            ]
            return _combine_variant_results(drug_name, parts)

    emit(10, "获取医保局文件")
    files_list = scheduler.get_or_fetch("nhsa_pdf", drug_name, lambda dn, fg, ek: find_drug_files(dn)) or []
    source_snapshot.save_files(drug_name, files_list)
    valid_files = [f for f in files_list if "_ts" not in f]

    def _code_prefix(f) -> str:
        m = re.match(r"^(YPS[WN])\d{9}", str(f.get("context", "")).split("：")[0].strip())
        return m.group(1) if m else ""

    def _generic_of(f) -> str:
        raw = str(f.get("context", "")).split("：")[0].strip()
        name = re.sub(r'^YPS[WN]\d{9}-', '', raw).strip() or drug_name
        return re.sub(r'[（(].*?[）)]', '', name).strip()

    # 1) 同一份文件在页面上可能重复列两次 → 按 URL 去重
    _seen_urls, _deduped = set(), []
    for f in valid_files:
        url = f.get("url")
        if url in _seen_urls:
            continue
        _seen_urls.add(url)
        _deduped.append(f)
    valid_files = _deduped

    # 2) 基本医保（YPSN）有申报时，丢掉商保创新药（YPSW）的申报材料：
    #    同一款药两个目录各报一次，内容重复，会产出重复行
    if any(_code_prefix(f) == "YPSN" for f in valid_files):
        _dropped = [f for f in valid_files if _code_prefix(f) == "YPSW"]
        if _dropped:
            logger.info("📄 已有基本医保申报，跳过 %d 份商保申报材料", len(_dropped))
        valid_files = [f for f in valid_files if _code_prefix(f) != "YPSW"]

    # 3) 同一通用名跨年份重复申报时只留最新年份（同一企业逐年补报的情况）
    _by_generic = {}
    for f in valid_files:
        _by_generic.setdefault(_generic_of(f), []).append(f)
    _latest = []
    _fallback_files: dict[str, dict[str, dict]] = {}
    _history_pdf: dict[str, list[dict]] = {}
    for _g, _fs in _by_generic.items():
        _max_year = max((f.get("year") or 0) for f in _fs)
        _kept = [f for f in _fs if (f.get("year") or 0) == _max_year]
        _latest.extend(_kept)
        # PDF 和 PPT 是互补的两份材料；最新年份缺某一种时，沿用更早年份的同一种，
        # 不能因为最新年只有 PDF 就把旧 PPT（指南等）整批丢掉。
        for _kind in ("pdf", "ppt"):
            if not any(f.get("type") == _kind for f in _kept):
                _older = [
                    f for f in _fs
                    if f.get("type") == _kind and (f.get("year") or 0) < _max_year
                ]
                if _older:
                    _fallback_files.setdefault(_g, {})[_kind] = max(
                        _older, key=lambda f: f.get("year") or 0
                    )
        _older_pdfs = [
            f for f in _fs
            if f.get("type") == "pdf" and (f.get("year") or 0) < _max_year
        ]
        if _older_pdfs:
            _history_pdf[_g] = sorted(
                _older_pdfs, key=lambda f: f.get("year") or 0, reverse=True
            )
    valid_files = _latest

    # 原名没查到申报材料时，用「编码层归一」的名字再试一次（只换搜索词，不改显示名）
    if not valid_files:
        alt_name = variant_normalized_name(drug_name)
        if alt_name != drug_name:
            logger.info("📄 %s 没查到申报材料，用归一化名 %s 再试一次", drug_name, alt_name)
            files_list = scheduler.get_or_fetch(
                "nhsa_pdf", alt_name, lambda dn, fg, ek: find_drug_files(dn)) or []
            source_snapshot.save_files(alt_name, files_list)
            valid_files = [f for f in files_list if "_ts" not in f]

    # 没有医保局申报材料（老药/常见仿制药）：走「NMPA 建档 → 官网说明书 → 解析」这条线，
    # 说明书里没有的字段先留空，不再跑网搜/百科/价格那些兜底
    if not valid_files:
        logger.info("📄 %s 没有医保局申报材料 → 走 NMPA 建档 + 官网说明书", drug_name)
        return _fetch_legacy_drug(drug_name, emit)

    grouped_files = {}
    for f in valid_files:
        raw_name = f.get("context", "").split("：")[0].strip()
        # 按「申报编号」分组，而不是按通用名：同一通用名可能有多家企业各交一份材料
        # （利妥昔单抗 2022 年就有 YPSN202200015 复宏汉霖、YPSN202200028 信达生物），
        # 按通用名分组会只剩一份，另一家直接丢失。
        code_match = re.match(r"^(YPS[WN]\d{9})", raw_name)
        group_id = code_match.group(1) if code_match else raw_name
        g_name = re.sub(r'^YPS[WN]\d{9}-', '', raw_name).strip()
        if not g_name: g_name = drug_name
        clean_group_name = re.sub(r'[（(].*?[）)]', '', g_name).strip()

        if group_id not in grouped_files:
            grouped_files[group_id] = {"pdf": [], "ppt": [], "name": clean_group_name}
        if f.get("type") == "pdf": grouped_files[group_id]["pdf"].append(f)
        elif f.get("type") == "ppt": grouped_files[group_id]["ppt"].append(f)

    def _file_generic_key(value: str) -> str:
        return re.sub(r"[\s（）()]", "", str(value or ""))

    for _g, _fallback in _fallback_files.items():
        for _group in grouped_files.values():
            if _file_generic_key(_group.get("name")) != _file_generic_key(_g):
                continue
            for _kind, _file in _fallback.items():
                if not _group.get(_kind):
                    _group[_kind].append(_file)
                    logger.info("📄 %s 最新年份没有 %s，沿用 %s 年文件",
                                _g, _kind.upper(), _file.get("year"))

    for _g, _history in _history_pdf.items():
        for _group in grouped_files.values():
            if _file_generic_key(_group.get("name")) == _file_generic_key(_g):
                _group.setdefault("history_pdf", []).extend(_history)

    all_extracted_products = []
    existing_brands = set()
    existing_china_inds = set()
    # 第一步 NMPA 已经拿到原研：先建原研行。后面 PDF 若是同一个药就合并，
    # 若是颗粒/口服溶液等其他产品再新建行。
    _add_nmpa_originator(all_extracted_products, drug_name, first_nmpa)
    for _prod in all_extracted_products:
        if _prod.get("brand_name"):
            existing_brands.add(str(_prod["brand_name"]))

    # ================= 第一步：官方建档 =================
    for _group_id, files in grouped_files.items():
        g_name = files.get("name") or drug_name
        emit(20, f"解析官方文件: {g_name}")
        latest_pdf = sorted(files["pdf"], key=lambda x: x.get("year", 0), reverse=True)[0] if files["pdf"] else None
        latest_ppt = sorted(files["ppt"], key=lambda x: x.get("year", 0), reverse=True)[0] if files["ppt"] else None
        
        if not latest_pdf and not latest_ppt: continue
        
        try:
            pdf_b = requests.get(latest_pdf["url"], headers=FILE_HEADERS, timeout=20).content if latest_pdf else None
            ppt_b = requests.get(latest_ppt["url"], headers=FILE_HEADERS, timeout=20).content if latest_ppt else None
        except Exception as e:
            logger.error(f"❌ [网络] 下载官方文件失败 ({g_name}): {e}")
            continue
        if pdf_b:
            source_snapshot.save_doc(latest_pdf["url"], pdf_b)
        if ppt_b:
            source_snapshot.save_doc(latest_ppt["url"], ppt_b)
        
        res = extract_medical_pdf_vision(pdf_b, ppt_b) or {}
        res["indications"] = [
            ind for ind in (res.get("indications") or [])
            if is_complete_indication_text(ind.get("indication_full") or ind.get("indication_short") or "")
        ]
        if pdf_b:
            # 申报材料里「新增适应症或功能主治 / 获批时间」那张表：能找到的获批时间就用上
            res["new_indication_dates"] = _collect_new_indication_dates(pdf_b)
        # 历史年度 PDF：不拿它们的旧说明书正文覆盖最新正文，只补各年「新增适应症」获批时间。
        history_pdfs = files.get("history_pdf") or []
        if history_pdfs:
            seen_dates = {
                (str(x.get("text") or ""), str(x.get("date") or ""))
                for x in (res.get("new_indication_dates") or [])
            }
            all_pdf_years = [
                (f.get("year") or 0)
                for f in (files.get("pdf") or []) + history_pdfs
            ]
            earliest_year = min(all_pdf_years) if all_pdf_years else 0
            latest_urls = {
                str(f.get("url") or "") for f in (files.get("pdf") or [])
            }
            for hf in history_pdfs:
                hurl = str(hf.get("url") or "")
                if not hurl or hurl in latest_urls:
                    continue
                try:
                    hb = requests.get(hurl, headers=FILE_HEADERS, timeout=20).content
                except Exception as exc:  # noqa: BLE001
                    logger.warning("📄 %s 历史 PDF 下载失败 %s: %s", g_name, hurl, exc)
                    continue
                if not hb:
                    continue
                source_snapshot.save_doc(hurl, hb)
                for item in _collect_new_indication_dates(hb):
                    key = (str(item.get("text") or ""), str(item.get("date") or ""))
                    if key in seen_dates:
                        continue
                    seen_dates.add(key)
                    res.setdefault("new_indication_dates", []).append(item)
                # 只有最初申报年的「说明书全部适应症」才对应初始适应症，
                # 它的获批时间可用该年首次上市时间；后面的年份不能拿这个日期套新适应症。
                if (hf.get("year") or 0) == earliest_year:
                    section, initial_date = _initial_indication_date_from_pdf(
                        hb, str(res.get("china_approval_date") or "").strip()
                    )
                    if initial_date and section:
                        key = (section, initial_date)
                        if key not in seen_dates:
                            seen_dates.add(key)
                            res.setdefault("new_indication_dates", []).append(
                                {"text": section, "date": initial_date}
                            )
        if pdf_b:
            regex_inds = extract_indications_from_pdf(pdf_b)
            if regex_inds:
                # PPT 里的指南/共识也当作“原始适应症”来源，交给同一套继承逻辑
                ppt_origins = [
                    {"indication_short": str(g.get("indication_short") or "").strip(), "guidelines": [g]}
                    for g in (res.get("guidelines") or [])
                ]
                # VLM 抽出的适应症只用来继承用法用量/规格；它的指南没有病名，
                # 挂上去会串（CLL 的指南挂到滤泡性淋巴瘤上）。指南统一用 PPT 那份带病名的。
                vlm_origins = [
                    {**ind, "guidelines": []} for ind in (res.get("indications") or [])
                ]
                _inherit_pdf_indication_fields(regex_inds, vlm_origins + ppt_origins)
                # 正则只抽到部分适应症时不能覆盖 VLM 抽出的完整列表；
                # 两边先去掉「病名+本品…」这类前缀，再按规范全文+规格合并；同一个 NHSA 材料
                # 经 PDF 正则和 VLM 两条路径抽出的同一适应症只保留一条。
                merged_inds: list[dict] = []
                seen_keys: set[tuple] = set()
                for ind in [*regex_inds, *(res.get("indications") or [])]:
                    clean_full = _strip_leading_disease_prefix(ind)
                    if clean_full != str(ind.get("indication_full") or ""):
                        ind = {**ind, "indication_full": clean_full}
                    spec = (
                        str(ind.get("specification") or "").strip()
                        or _strength_from_text(ind.get("indication_full") or "")
                    )
                    key = (
                        _canonical_indication_full_key(ind)
                        or _indication_norm_key(ind.get("indication_short") or ""),
                        spec,
                    )
                    if key[0] and key in seen_keys:
                        continue
                    if key[0]:
                        seen_keys.add(key)
                    merged_inds.append(ind)
                res["indications"] = merged_inds

        final_name = res.get("cover_drug_name") or g_name
        for junk in ["企业名称", "企业", "申报", "药品名称"]:
            if junk in final_name: final_name = final_name.split(junk)[0]
        
        brand = _clean_brand_name(res.get("brand_name", ""))
        dosage_f = _normalize_dosage_form(res.get("dosage_form", ""))
        
        # 厂家归一；原研/仿制先看 PDF/PPT 注册分类（第二步），厂家字典只做最后兜底
        raw_mfr = _local_simplify_manufacturer(res.get("manufacturer", ""))
        final_mfr = raw_mfr
        # 厂家名称仍按原研厂家字典做标准名归一，但不在这里决定原研/仿制
        for alias, standard_name in ORIGIN_MFR_MAPPING.items():
            if alias in raw_mfr.lower():
                final_mfr = standard_name
                break
        if brand and final_mfr and _brand_is_manufacturer_like(brand, final_mfr):
            logger.warning("📄 忽略像厂家名的商品名: %s / %s", brand, final_mfr)
            brand = ""
        origin_type = _judge_origin_by_reg(res.get("registration_category", ""))
        
        origin_region = _judge_origin_region(
            res.get("first_launch_country", ""), res.get("approval_number", ""), final_mfr
        )

        if brand: existing_brands.add(brand)

        if res.get("indication_approval_times"):
            ppt_time_dict = {}
            for item in res["indication_approval_times"]:
                k = _normalize_disease_with_dict(item.get("indication_short", ""))
                v = _validate_date(item.get("approval_date", ""))
                if k and v: ppt_time_dict[k] = v
            
            for k, v in ppt_time_dict.items():
                candidates = [
                    ind for ind in res.get("indications", [])
                    if _normalize_disease_with_dict(ind.get("indication_short", "")) == k
                    and not ind.get("approval_date")
                ]
                if not candidates:
                    continue
                # 同一病名可能对应多条适应症（不同联合方案/线数），PPT 只给病名和时间，
                # 无法判断属于哪一条；按方案 A 宁可留空，也不把时间串到别的行
                if len(candidates) > 1:
                    logger.info(f"⚠️ 获批时间同名多行，跳过避免串行: {k} x{len(candidates)}")
                    continue
                candidates[0]["approval_date"] = v

        cleaned_inds = []
        raw_inds = res.get("indications", [])
        
        if raw_inds:
            seen_keys = set()
            for ind in raw_inds:
                # 👇 防幻觉：强制校准疾病名
                raw_short = ind.get("indication_short", "")
                raw_full = ind.get("indication_full", "")
                if "系统性红斑狼疮" in raw_full or "SLE" in raw_full:
                    if "狼疮肾炎" in raw_short or "LN" in raw_short:
                        raw_short = "系统性红斑狼疮"
                elif "狼疮肾炎" in raw_full or "狼疮性肾炎" in raw_full:
                    if "系统性红斑狼疮" in raw_short:
                        raw_short = "活动性狼疮性肾炎" if "活动性" in raw_full else "狼疮肾炎"

                short = _clean_disease_name(raw_short)
                if not short: continue
                
                target_short = _normalize_disease_with_dict(short)
                spec = str(ind.get("specification") or "").strip()
                if not spec:
                    spec = _strength_from_text(ind.get("indication_full", ""))
                dedupe_key = (target_short, spec)
                from_pdf = bool(ind.get("_from_pdf"))
                if not from_pdf and dedupe_key in seen_keys:
                    for existing in cleaned_inds:
                        if existing["indication_short"] == target_short and existing.get("specification", "") == spec and not existing.get("approval_date"):
                            existing["approval_date"] = _validate_date(ind.get("approval_date", ""))
                            break
                    continue
                
                if not from_pdf:
                    seen_keys.add(dedupe_key)
                existing_china_inds.add(target_short)
                
                dosage_dict = {}
                if ind.get("dosage_full"):
                    dosage_dict = _parse_dosage_fields(ind.get("dosage_full"))

                cleaned_inds.append({
                    "indication_short": target_short,
                    "specification": spec,
                    "indication_full": ind.get("indication_full", target_short),
                    "approval_country": "中国", 
                    "approval_date": _validate_date(ind.get("approval_date", "")),
                    "dosage_full": ind.get("dosage_full", ""), 
                    "guidelines": ind.get("guidelines", []),
                    **dosage_dict
                })

        if raw_inds and res.get("indication_approval_times"):
            for ppt_ind in res["indication_approval_times"]:
                ppt_short = _normalize_disease_with_dict(ppt_ind.get("indication_short", ""))
                ppt_date = _validate_date(ppt_ind.get("approval_date", ""))
                if not ppt_short or not ppt_date: continue
                
                exists_in_final = any(ppt_short == i["indication_short"] for i in cleaned_inds)
                if not exists_in_final:
                    if ppt_short in {"恶性肿瘤", "肿瘤", "癌症", "实体瘤"} or len(ppt_short) > 12:
                        continue
                    # 已有完整全文覆盖同一病名时，不再补一条“全称=简称”的碎片行
                    if _disease_covered(ppt_short, cleaned_inds):
                        continue
                    cleaned_inds.append({
                        "indication_short": ppt_short, "indication_full": ppt_short,
                        "approval_country": "中国", "approval_date": ppt_date, "guidelines": []
                    })
                    existing_china_inds.add(ppt_short)

        cleaned_inds = _split_numbered_indications(cleaned_inds)

        # 上市后医保申报材料里的「申请调出适应症」不在现行说明书正文里时，
        # 也要补成一行（如奥拉帕利前列腺癌单药）；医保状态仍由医保字典计算。
        for item in res.get("new_indication_dates") or []:
            raw_text = str(item.get("text") or "")
            plan_match = re.search(r"(?:申请)?调出适应症\s*[：:]\s*(.+)", raw_text)
            if not plan_match:
                continue
            body = re.sub(r"。?\s*(?:是|否)[，,][^。]*$", "", plan_match.group(1)).strip()
            if not body:
                continue
            if any(_indication_norm_key(i.get("indication_full")) == _indication_norm_key(body)
                   for i in cleaned_inds):
                continue
            plan_date = _validate_date(str(item.get("date") or ""))
            plan_ind = _plan_removed_indication(body, plan_date)
            cleaned_inds.append(plan_ind)
            if plan_ind["indication_short"]:
                existing_china_inds.add(plan_ind["indication_short"])
            logger.info("📄 [医保申报] 补申请调出适应症: %s / %s（%s）",
                        final_name, body[:40], plan_date or "日期未知")

        # PPT 首页也会写「拟申请调出医保适应症」；PDF 表格没有时在这里补。
        for body in res.get("planned_removed_indications") or []:
            body = str(body or "").strip()
            if not body:
                continue
            if any(_indication_norm_key(i.get("indication_full")) == _indication_norm_key(body)
                   for i in cleaned_inds):
                continue
            plan_ind = _plan_removed_indication(body)
            cleaned_inds.append(plan_ind)
            if plan_ind["indication_short"]:
                existing_china_inds.add(plan_ind["indication_short"])
            logger.info("📄 [PPT医保申报] 补拟申请调出适应症: %s / %s", final_name, body[:40])

        # 用申报材料「新增适应症」表里的获批时间回填（按适应症全文匹配，匹配不上就留空）
        # 同一适应症命中多条时取日期最新的。
        date_by_idx: dict[int, str] = {}
        for item in res.get("new_indication_dates") or []:
            text = str(item.get("text") or "")
            # 表格里的日期也要过校验：实测出现过 2028-03-19 这种未来日期
            date = _validate_date(str(item.get("date") or ""))
            if not text or not date:
                continue
            for idx, ind in enumerate(cleaned_inds):
                if ind.get("approval_date"):
                    continue
                if not _indication_text_matches_date(text, ind):
                    continue
                if date > date_by_idx.get(idx, ""):
                    date_by_idx[idx] = date
        for idx, date in date_by_idx.items():
            ind = cleaned_inds[idx]
            if ind.get("approval_date"):
                continue
            ind["approval_date"] = date
            logger.info(
                "📅 新增适应症获批时间: %s / %s -> %s",
                final_name, ind.get("indication_short") or "", date,
            )
        if res.get("guidelines"):
            _attach_ppt_guidelines(res["guidelines"], cleaned_inds)

        prod = {
            "generic_name": final_name, 
            "brand_name": brand, 
            "manufacturer": final_mfr,
            "origin_type": origin_type,
            "origin_region": origin_region,
            "price_market": "",
            # 申报材料里的「首次上市时间」就是药品上市时间（PDF 优先，其次 PPT）
            "china_approval_date": (
                _validate_date(res.get("china_approval_date", ""))
                or _validate_date(res.get("generic_first_listing", ""))
            ),
            "dosage_form": dosage_f, 
            "specification": res.get("specification", ""),
            "indications": cleaned_inds if cleaned_inds else [{"indication_short": "", "approval_country": "中国"}],
            "nhsa_pdf_url": latest_pdf["url"] if latest_pdf else "", 
            "nhsa_ppt_url": latest_ppt["url"] if latest_ppt else "",
            # 申报材料里写的参照药品（生物类似药才有），供百科补原研时使用
            "_reference_brand": res.get("reference_brand", "")
        }
        if not _merge_pdf_into_originator(all_extracted_products, prod):
            all_extracted_products.append(prod)

    # PDF/PPT 注册分类已经给出原研/仿制的，保持不动；没有给出的才用 NMPA 初步判断
    _apply_nmpa_origin_preliminary(all_extracted_products, drug_name)

    # 完整档：商品名、上市时间、适应症、用法用量都齐，不再跑说明书补充/说明书链接
    for prod in all_extracted_products:
        if _material_is_complete(prod):
            prod["_skip_manual"] = True

    # 大模型归一：整药批量一次，替代“简称靠字典”的路径
    if INDICATION_MODE == "llm" and all_extracted_products:
        emit(42, "大模型归一适应症")
        try:
            stats = indication_llm.normalize_products(
                all_extracted_products,
                model=LLM_INDICATION_MODEL,
                thinking=LLM_INDICATION_THINKING,
            )
            logger.info(f"[适应症LLM] updated={stats['updated']} failed={stats['failed']} "
                        f"batches={stats['batches']} cost=¥{stats['cost_cny']}")
        except Exception as exc:
            logger.warning(f"[适应症LLM] 归一失败，回退正则: {exc}")


    # ================= 第一步半：用通用名+厂家+上市时间补本品商品名 =================
    emit(45, "补本品商品名")
    _fill_brand_from_metadata(all_extracted_products)

    # 所有网搜的第一步：先查百度百科补上市时间/适应症，查不到才走后面的搜索
    emit(47, "百科补上市时间/适应症")
    _fill_product_info_from_baike(all_extracted_products)

    # ================= 第二步：网搜查漏补缺 =================
    emit(50, "全网搜索兜底")
    
    origin_manufacturers = [p["manufacturer"] for p in all_extracted_products if p.get("origin_type") == "原研"]
    primary_origin_mfr = origin_manufacturers[0] if origin_manufacturers else ""
    origin_generic_names = [p["generic_name"] for p in all_extracted_products if p.get("origin_type") == "原研"]
    primary_generic_name = origin_generic_names[0] if origin_generic_names else drug_name
    primary_generic_name = variant_normalized_name(primary_generic_name) or primary_generic_name

    # ================= 第二步：仿制药先走 NMPA 建档 → CDE 说明书 =================
    # 不再先「网搜商品名」：NMPA 境内生产药品又快又准（厂家/批准文号/年份/剂型/规格/商品名）
    emit(82, "仿制药：NMPA 建档")
    generics_info = _add_latest_generics(
        all_extracted_products, primary_generic_name, _recent_cutoff(), existing_brands)
    emit(84, "仿制药：CDE 说明书")
    _enrich_generic_manuals(all_extracted_products)

    incomplete_products = [
        p for p in all_extracted_products
        if not p.get("_skip_manual") and not _material_is_complete(p)
    ]
    if incomplete_products:
        emit(85, "补厂家官网说明书")
        _fill_manual_from_pdf(incomplete_products)
        emit(85, "补充说明书（CDE/用药助手/医学百科/百科）")
        _supplement_public_sources(incomplete_products)

    # ================= 第二步之后：网搜查漏补缺 =================
    emit(50, "全网搜索兜底")

    r1 = ds_search(f"{drug_name} 中文商品名 有哪些品牌 获批上市", 10)
    if r1:
        prompt_base = f"""提取所有中文商品名及厂家。必须列出资料中出现的全部中文商品名，不能只返回一个；英文商品名不要。输出JSON：{{"products":[{{"brand_name":"", "manufacturer":""}}]}}资料：{r1}"""
        base_obj = _call_llm(prompt_base, BaseInfoResult, stage="brand")
        
        if base_obj and base_obj.products:
            for p in base_obj.products:
                clean_brand = _clean_brand_name(p.get("brand_name", ""))
                if not clean_brand or not _is_chinese_brand(clean_brand) or not _is_plausible_brand(clean_brand):
                    continue
                if not _brand_matches_generic(drug_name, clean_brand):
                    continue
                
                raw_mfr = _local_simplify_manufacturer(p.get("manufacturer", "").strip())
                if not raw_mfr or raw_mfr in ["未提及", "未知", "暂无"]:
                    continue
                
                is_origin_match = False
                final_mfr = raw_mfr
                
                for alias, standard_name in ORIGIN_MFR_MAPPING.items():
                    if alias in raw_mfr.lower():
                        is_origin_match = True
                        final_mfr = standard_name
                        break
                
                has_official = any(
                    p.get("nhsa_pdf_url") or p.get("nhsa_ppt_url") for p in all_extracted_products
                )
                cutoff = _recent_cutoff()
                existing_inds = [
                    ind for p in all_extracted_products for ind in (p.get("indications") or [])
                    if str(ind.get("indication_short") or "").strip()
                ]
                existing_inds.extend(known_indications or [])
                existing_hint = "；".join(
                    str(ind.get("indication_short") or "") for ind in existing_inds[:20]
                )
                # 有官方 NHSA 档案时，申报后新获批统一由 _add_recent_indications_from_news
                # 多查询+来源校验处理；这里不再用旧单次搜索重复提取。
                hits_all = [] if has_official else ds_search(
                    f"{primary_generic_name} {clean_brand} 全部适应症 获批时间", 8
                )
                prompt_all = f"""请从以下资料中，提取【{clean_brand}】最近一年（{cutoff} 之后）新获批或新增的适应症。严格输出JSON：
                {{"china_listing_date": "首次上市时间(YYYY-MM)","indications": [{{"indication_short": "极简病名","indication_full": "完整描述","approval_date": "获批时间(YYYY-MM)","dosage_full": "用法用量"}}]}}
                【死命令】
                1. 只输出 {cutoff} 之后新获批/新增的适应症；更早的不要输出。
                2. 下面这些已有适应症不要重复输出：{existing_hint or "无"}
                3. 没有新适应症就返回 "indications": []。
                资料：{hits_all}"""
                res_all = _call_llm(prompt_all, WebPatchResult, stage="web") if hits_all else None

                # 第二路：只搜最近一年新获批/新增的适应症
                hits_latest = [] if has_official else ds_search(
                    f"{primary_generic_name} {clean_brand} 最新获批适应症 新增适应症 NMPA {cutoff}", 6
                )
                res_latest = _call_llm(f"""只提取【{clean_brand}】在 {cutoff} 之后新获批/新增的适应症。严格输出JSON：
                {{"indications": [{{"indication_short": "极简病名","indication_full": "完整描述","approval_date": "获批时间(YYYY-MM)"}}]}}
                已有适应症不要重复：{existing_hint or "无"}；没有新适应症返回 []。
                资料：{hits_latest}""", WebPatchResult, stage="web") if hits_latest else None

                new_inds = []
                web_listing_date = ""
                if res_all:
                    web_listing_date = _validate_date(res_all.china_listing_date)
                for res_obj in (res_all, res_latest):
                    if not res_obj or not res_obj.indications:
                        continue
                    for ind in res_obj.indications:
                        short = _normalize_disease_with_dict(_clean_disease_name(ind.get("indication_short", "")))
                        if not short: continue
                        new_inds.append({
                            "indication_short": short, "indication_full": ind.get("indication_full", short),
                            "approval_country": "中国", "approval_date": "",
                            "dosage_full": ind.get("dosage_full", ""), "guidelines": [],
                            "_web_new": True,
                        })

                # 官方档案已有：只补“官方没覆盖”的新适应症
                if has_official and new_inds:
                    new_inds = _drop_covered_web_inds(new_inds, existing_inds)

                if new_inds:
                    for ind in new_inds:
                        existing_china_inds.add(ind["indication_short"])
                    if has_official:
                        new_inds = _keep_recent_web_inds(new_inds, cutoff)

                if new_inds:
                    existing_products = [
                        prod for prod in all_extracted_products
                        if _clean_brand_name(prod.get("brand_name", "")) == clean_brand
                    ]
                    if existing_products:
                        # PDF 正文优先；但官方 PDF 之后新获批的适应症（如 HES）要补进来。
                        # 这些行标记 _web_new，展示时不继承官方 PDF/PPT 链接。
                        for prod in existing_products:
                            have = {i.get("indication_short", "") for i in prod.get("indications", [])}
                            for ind in new_inds:
                                if ind["indication_short"] not in have:
                                    prod.setdefault("indications", []).append(dict(ind))
                            if not prod.get("manufacturer"):
                                prod["manufacturer"] = final_mfr
                            if web_listing_date and not prod.get("china_approval_date"):
                                prod["china_approval_date"] = web_listing_date
                    else:
                        web_region = (
                            all_extracted_products[0].get("origin_region", "")
                            if all_extracted_products
                            else _judge_origin_region("", "", final_mfr)
                        )
                        web_origin_type = "原研" if is_origin_match else ""
                        if not web_origin_type:
                            web_origin_type = next(
                                (p.get("origin_type", "") for p in all_extracted_products if p.get("origin_type")), ""
                            )
                        # 这家厂家 NMPA 已经建档了（商品名可能还空着）：补商品名，不另起一行
                        same_mfr = next(
                            (prod for prod in all_extracted_products
                             if final_mfr
                             and normalize_manufacturer(prod.get("manufacturer", "")) == final_mfr),
                            None,
                        )
                        if same_mfr is not None:
                            if not str(same_mfr.get("brand_name") or "").strip():
                                same_mfr["brand_name"] = clean_brand
                            existing_brands.add(clean_brand)
                            continue
                        all_extracted_products.append({
                            "generic_name": primary_generic_name, "brand_name": clean_brand, "manufacturer": final_mfr,
                            "origin_type": web_origin_type,
                            "origin_region": web_region,
                            "price_market": "",
                            "china_approval_date": web_listing_date,
                            "dosage_form": "注射剂", "specification": "", "indications": new_inds, "nhsa_pdf_url": "", "nhsa_ppt_url": ""
                        })
                    existing_brands.add(clean_brand)

    # ================= 第三步：仅给原研搜 FDA，且补齐时间 =================
    for prod in all_extracted_products:
        if prod.get("origin_type") == "原研" and prod.get("origin_region") != "国产":
            brand = prod["brand_name"] or prod["generic_name"]
            hits_ov = _hits_about_drug(prod, ds_search(f"{brand} FDA获批 适应症 商品名", 4))
            if not hits_ov:
                # 资料里一条都没提到这个药 → 直接跳过，宁可不写也不编
                continue
            prompt_ov = f"""提取国外获批适应症，并带上该适应症对应的商品名。输出JSON：
{{"overseas_indications": [{{"brand_name": "", "country": "美国", "indication_short": "", "approval_date": ""}}]}}
资料：{hits_ov}"""
            web_ov = _call_llm(prompt_ov, WebPatchResult, stage="web")
            _apply_overseas_indications(prod, web_ov, hits_ov, existing_china_inds, brand)

    # ================= 第三步半：商品名缺失补全 =================
    emit(88, "网搜补全商品名")
    _enrich_missing_brands(all_extracted_products)

    # ================= 第三步半之一：百科补原研 =================
    emit(89, "百科补原研")
    _build_originator_from_baike(all_extracted_products, primary_generic_name)

    # 到这一步一个产品都没有，说明医保局没有这家药的申报材料（老药/常见仿制药），
    # 网搜建一条基础行，否则前端只会显示「未查到」；先建档再做原研/仿制判定
    _build_product_from_web(drug_name, all_extracted_products)
    _infer_origin_types(all_extracted_products)

    # ================= 第三步半之后：补缺失用法用量 =================
    emit(90, "补用法用量")
    _enrich_missing_dosage(all_extracted_products)

    emit(90, "补官方信息")
    _enrich_official(all_extracted_products)
    # 入库/显示前再统一纠一次药名（PDF 文本层带来的异体字）
    for prod in all_extracted_products:
        prod["generic_name"] = variant_normalized_name(prod.get("generic_name")) or str(prod.get("generic_name") or "")
    _merge_duplicate_products(all_extracted_products)
    _add_recent_indications_from_news(all_extracted_products, primary_generic_name)

    emit(91, "查说明书链接")
    _fill_manual_links(all_extracted_products)

    emit(93, "补价格")
    _enrich_market_price(all_extracted_products)

    # ================= 第四步：时间兜底 =================
    for prod in all_extracted_products:
        if prod["china_approval_date"]: continue
        dates = [i.get("approval_date") for i in prod["indications"] if i.get("approval_country") == "中国" and i.get("approval_date")]
        if dates:
            dates.sort()
            prod["china_approval_date"] = dates[0]
                
        prod["drug_type"] = "生物药/化学药"

    # 网搜/百科补进来的适应症在第一次归一之后才出现，这里补一轮（只处理没归一的），
    # 保证每一行都有「简称=大类 / 分型=具体病名」
    if INDICATION_MODE == "llm" and all_extracted_products:
        try:
            stats2 = indication_llm.normalize_products(
                all_extracted_products,
                model=LLM_INDICATION_MODEL,
                thinking=LLM_INDICATION_THINKING,
                only_missing=True,
            )
            if stats2["updated"]:
                logger.info(f"[适应症LLM] 补归一 {stats2['updated']} 条，cost=¥{stats2['cost_cny']}")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[适应症LLM] 补归一失败: {exc}")

    # 所有产品/适应症（含网搜、百科生成的）都齐了之后再统一清洗简称/分型
    _regex_short_cleanup(all_extracted_products)
    _normalize_indication_outputs(all_extracted_products)
    _mark_low_source_products(all_extracted_products)

    _fill_missing_approval_dates(all_extracted_products)

    return {
        "generic_name": drug_name, "drug_type": "生物药/化学药",
        "products": all_extracted_products[:MAX_PRODUCTS],
        # 仿制药提示：境内共几家、这次建了几家、是否被 3 家上限截断
        "generics_total": int((generics_info or {}).get("total") or 0),
        "generics_added": int((generics_info or {}).get("added") or 0),
        "generics_truncated": bool((generics_info or {}).get("truncated")),
        "fetch_time": datetime.now().strftime("%Y-%m-%d")
    }

def fetch_new_drug(drug_name: str, progress_callback=None, known_indications: list[dict] | None = None) -> dict:
    """对外入口：标记当前药品，保证搜索/LLM 用量能归到药名下。"""
    cde_source.clear_browser_error()
    token = usage_store.set_drug(drug_name)
    try:
        data = _fetch_new_drug_impl(drug_name, progress_callback, known_indications)
        if cde_source.browser_error():
            raise RuntimeError(cde_source.browser_error())
        return data
    finally:
        usage_store.reset_drug(token)


def update_existing_drug(drug_name: str, existing_data: dict, progress_callback=None) -> dict:
    """已在库药品的增量检查。

    只做两件事：
    1. NMPA 当前列表里库中没有的厂家/产品 → 新产品；
    2. 原研药网搜「商品名 + 最新在华获批」→ 库里没有的新适应症。

    已有 APPROVED 行不在这里覆盖；新行由 main 写入 DRAFT。
    existing_data 是 main 传入的该药在库行（扁平后的 dict 列表。
    """
    emit = progress_callback or (lambda p, s: None)
    rows = existing_data if isinstance(existing_data, list) else []
    if not rows:
        return {"products": []}

    generic = str(rows[0].get("generic_name") or drug_name or "").strip()

    def norm_ind(text: str) -> str:
        return re.sub(r"[\s，,。；;：:、（）()\[\]【】]", "", str(text or "")).lower()

    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        key = (
            str(row.get("generic_name") or generic).strip(),
            str(row.get("brand_name") or "").strip(),
            str(row.get("manufacturer") or "").strip(),
        )
        groups.setdefault(key, []).append(row)
    if not groups:
        return {"products": []}
    actual_originator_key = next(
        (key for key, items in groups.items()
         if any(str(x.get("origin_type") or "") == "原研" for x in items)),
        None,
    )
    originator_key = actual_originator_key or next(iter(groups))

    def indications_from(items: list[dict]) -> list[dict]:
        out, seen = [], set()
        for row in items:
            short = str(row.get("indication_short") or "").strip()
            full = str(row.get("indication_full") or short).strip()
            if not short and not full:
                continue
            key = (norm_ind(short), norm_ind(full))
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "indication_short": short or full[:20],
                "indication_full": full or short,
                "approval_country": str(row.get("approval_country") or "中国"),
                "approval_date": str(row.get("indication_approval_date") or ""),
            })
        return out

    def product_fields(items: list[dict]) -> dict:
        first = items[0]
        return {
            "generic_name": generic,
            "brand_name": str(first.get("brand_name") or "").strip(),
            "manufacturer": str(first.get("manufacturer") or "").strip(),
            "origin_type": str(first.get("origin_type") or "").strip(),
            "origin_region": str(first.get("origin_region") or "").strip(),
            "china_approval_date": str(first.get("china_approval_date") or "").strip(),
            "dosage_form": str(first.get("dosage_form") or "").strip(),
            "specification": str(first.get("specification") or "").strip(),
            "price_market": str(first.get("price_market") or "").strip(),
            "manual_url": str(first.get("manual_url") or "").strip(),
        }

    existing_mfrs = {
        normalize_manufacturer(str(r.get("manufacturer") or ""))
        for r in rows
    }
    existing_mfrs.discard("")
    existing_brands_by_mfr: dict[str, set[str]] = {}
    for r in rows:
        mfr_key = normalize_manufacturer(str(r.get("manufacturer") or ""))
        if mfr_key:
            existing_brands_by_mfr.setdefault(mfr_key, set()).add(
                str(r.get("brand_name") or "").strip()
            )

    def is_existing_product(mfr_key: str, brand: str) -> bool:
        if mfr_key not in existing_mfrs:
            return False
        brands = existing_brands_by_mfr.get(mfr_key, set())
        if not brand or not brands or "" in brands:
            return True
        return brand in brands

    originator_items = groups.get(originator_key) or []
    base_inds = [
        ind for ind in indications_from(originator_items)
        if ind.get("approval_country") == "中国"
    ]
    if not base_inds:
        base_inds = indications_from(next(iter(groups.values())))
    new_products: list[dict] = []
    new_mfrs: set[str] = set()
    new_product_keys: set[tuple[str, str]] = set()

    # 1) NMPA 境内：库里没有的厂家 = 新产品
    emit(70, "检查 NMPA 新增厂家")
    try:
        data = nmpa_source.list_domestic(generic, max_details=5) or {}
        for_domestic = True
    except nmpa_source.NmpaError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("🌐 [NMPA在库查新] %s 境内查询失败: %s", generic, exc)
        for_domestic = False
        data = {}
    if for_domestic:
        for item in data.get("rows") or []:
            mfr = normalize_manufacturer(str(item.get("manufacturer") or ""))
            if not mfr:
                continue
            brand = _clean_brand_name(str(item.get("brand_name") or ""))
            if brand and not _is_chinese_brand(brand):
                brand = ""
            if is_existing_product(mfr, brand) or (mfr, brand) in new_product_keys:
                continue
            year = item.get("year")
            date = f"{year}年" if isinstance(year, int) and 1950 <= year <= 2100 else ""
            origin = _judge_origin_by_reg(str(item.get("reg_category") or "")) or "仿制"
            new_products.append({
                "generic_name": generic,
                "brand_name": brand,
                "manufacturer": mfr,
                "origin_type": origin,
                "origin_region": "国产",
                "china_approval_date": date,
                "dosage_form": str(item.get("dosage_form") or ""),
                "specification": str(item.get("specification") or ""),
                "indications": [dict(i) for i in base_inds],
                "price_market": "",
                "manual_url": "",
                "data_note": "参考原研" if base_inds else "",
                "_from_nmpa": True,
            })
            new_mfrs.add(mfr)
            existing_mfrs.add(mfr)
            existing_brands_by_mfr.setdefault(mfr, set()).add(brand)
            new_product_keys.add((mfr, brand))
    # 2) NMPA 境外：库里没有的厂家 = 新产品（只有境外才取）
    try:
        hit = nmpa_source.lookup(generic) or {}
    except nmpa_source.NmpaError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("🌐 [NMPA在库查新] %s 境外查询失败: %s", generic, exc)
        hit = {}
    if hit:
        if hit.get("found") and hit.get("scope") == "境外生产药品":
            mfr = normalize_manufacturer(str(hit.get("manufacturer") or hit.get("holder") or ""))
            if mfr:
                brand = _clean_brand_name(str(hit.get("brand_name") or ""))
                if brand and not _is_chinese_brand(brand):
                    brand = ""
                if not (is_existing_product(mfr, brand) or (mfr, brand) in new_product_keys):
                    approved = _validate_date(str(hit.get("approved_date") or ""))
                    year_match = re.search(r"(19|20)\d{2}", str(hit.get("reg_no") or ""))
                    date = approved or (f"{year_match.group(0)}年" if year_match else "")
                    year_match_date = re.search(r"(19|20)\d{2}", date)
                    new_products.append({
                        "generic_name": generic,
                        "brand_name": brand,
                        "manufacturer": mfr,
                        # 境外生产药品按口径是进口原研；不能因为库内已有原研就标成仿制
                        "origin_type": "原研",
                        "origin_region": "进口",
                        "china_approval_date": date,
                        "dosage_form": str(hit.get("dosage_form") or ""),
                        "specification": str(hit.get("specification") or ""),
                        "indications": [dict(i) for i in base_inds],
                        "price_market": "",
                        "manual_url": "",
                        "data_note": "参考原研" if base_inds else "",
                        "_from_nmpa": True,
                    })
                    new_mfrs.add(mfr)
                    existing_mfrs.add(mfr)
                    existing_brands_by_mfr.setdefault(mfr, set()).add(brand)
                    new_product_keys.add((mfr, brand))
    # 3) 原研新适应症：商品名 + 最新在华获批（仿制不自动加）
    emit(75, "网搜原研最新在华获批适应症")
    originator = originator_items[0] if actual_originator_key else None
    if originator is not None:
        brand = str(originator.get("brand_name") or "").strip() or generic
        known_names = {
            norm_ind(r.get("indication_short"))
            for r in originator_items if str(r.get("indication_short") or "").strip()
        }
        known_full = {
            norm_ind(r.get("indication_full"))
            for r in originator_items if str(r.get("indication_full") or "").strip()
        }
        try:
            hits = ds_search(f"{brand} 最新在华获批", 8)
        except Exception as exc:  # noqa: BLE001
            logger.warning("🔎 [在库新适应症] %s 搜索失败: %s", brand, exc)
            hits = []
        if hits:
            prompt = f"""请从资料里提取【{brand}】（通用名：{generic}）最近在中国新获批/新增的适应症。
严格输出JSON：{{"indications":[{{"indication_short":"极简病名","indication_full":"完整描述","approval_date":"YYYY-MM"}}]}}
【死命令】
1. 只提取资料里明确属于本药、近期新获批/新增的适应症；资料讲的是别的药不要提取。
2. 已经入库的这些不要重复输出：{('、'.join(sorted(known_names)) or '无')}
3. 找不到就返回 "indications": []；不要编造。
资料：{hits}"""
            result = _call_llm(prompt, WebPatchResult, stage="web")
            new_inds: list[dict] = []
            seen_new: set[str] = set()
            for item in (getattr(result, "indications", None) or []):
                short = _clean_disease_name(str(item.get("indication_short") or ""))
                full = _clean_indication_text(str(item.get("indication_full") or short))
                if not short and not full:
                    continue
                if not short:
                    short = full[:20]
                s_key, f_key = norm_ind(short), norm_ind(full)
                if s_key in known_names or f_key in known_full or s_key in seen_new:
                    continue
                seen_new.add(s_key)
                new_inds.append({
                    "indication_short": short,
                    "indication_full": full or short,
                    "approval_country": "中国",
                    "approval_date": _validate_date(str(item.get("approval_date") or "")),
                    "guidelines": [],
                })
            if new_inds:
                product = product_fields(originator_items)
                product["indications"] = new_inds
                product["data_note"] = ""
                new_products.append(product)

    # 4) 新行补充：说明书链接、价格（已有行不覆盖）
    if new_products:
        try:
            need_manual = [p for p in new_products if not str(p.get("manual_url") or "").strip()]
            if need_manual:
                _fill_manual_links(need_manual)
        except Exception as exc:  # noqa: BLE001
            logger.warning("📘 [在库新行] 说明书链接补充失败: %s", exc)
        try:
            _enrich_market_price(new_products)
        except Exception as exc:  # noqa: BLE001
            logger.warning("💰 [在库新行] 价格补充失败: %s", exc)

    return {"products": new_products[:MAX_PRODUCTS]}
