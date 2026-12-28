import json
import asyncio
import html
import os
import re
import uuid
import unicodedata
import logging
from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from urllib.parse import quote
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import or_
from datetime import datetime, timedelta

from config import QUERY_CONCURRENCY, QUERY_MAX_BATCH, INDICATION_DICTS, INSURANCE_ALIASES, LLM_OVERWRITE_APPROVED
from db import init_db, get_db, SessionLocal
from models import AuditLog, Drug, Feedback
import usage_store
from auth import actor_snapshot, require_admin, require_user, resolve_session, write_audit
from auth_routes import router as auth_router
from agent import (
    fetch_new_drug,
    update_existing_drug,
    normalize_manufacturer,
    normalize_specification,
    variant_normalized_name,
    _normalize_disease_with_dict,
)
import cde_source
import nmpa_source
from market_module.app import app as market_app
from disease_terms import DISEASE_ALIASES, DISEASE_VARIANTS
from disease_routes import router as disease_router

os.environ["ANYIO_BACKEND"] = "asyncio"

logger = logging.getLogger(__name__)
AUDIT_RETENTION_DAYS = int(os.getenv("YPCX_AUDIT_RETENTION_DAYS", "180"))

# 人工补全时不允许改的字段（PDF/医保/指南等权威字段）
LOCKED_EDIT_FIELDS = {
    "china_approval_date", "indication_full", "drug_insurance_date", "insurance_status_text",
    "guideline_name", "guideline_recommendation", "nhsa_pdf_url", "nhsa_ppt_url",
    "insurance_category", "insurance_restriction", "dosage_form", "specification",
}

app = FastAPI(title="药品信息查询")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _page_file(name: str) -> FileResponse:
    return FileResponse(os.path.join(BASE_DIR, name), media_type="text/html")


@app.get("/", include_in_schema=False)
def page_index():
    return _page_file("index.html")


@app.get("/index.html", include_in_schema=False)
def page_index_file():
    return _page_file("index.html")


@app.get("/login", include_in_schema=False)
@app.get("/login.html", include_in_schema=False)
def page_login():
    return _page_file("login.html")


@app.get("/change-password", include_in_schema=False)
@app.get("/change-password.html", include_in_schema=False)
def page_change_password():
    return _page_file("change-password.html")


@app.get("/admin", include_in_schema=False)
@app.get("/admin.html", include_in_schema=False)
def page_admin():
    return _page_file("admin.html")


@app.get("/market.html", include_in_schema=False)
def page_market():
    return _page_file("market.html")


@app.get("/disease", include_in_schema=False)
@app.get("/disease.html", include_in_schema=False)
def page_disease():
    return _page_file("disease.html")


@app.get("/disease-atlas/{atlas_key}", include_in_schema=False)
def page_disease_atlas(atlas_key: str):
    if not re.fullmatch(r"[a-z0-9_]{1,60}", atlas_key or ""):
        raise HTTPException(status_code=404, detail="图谱不存在")
    path = os.path.join(BASE_DIR, "disease_atlases", f"{atlas_key}.html")
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="图谱不存在")
    return FileResponse(path, media_type="text/html")


@app.get("/disease-atlas-assets/{filename}", include_in_schema=False)
def disease_atlas_asset(filename: str):
    if not re.fullmatch(r"[a-z0-9_]{1,60}\.png", filename or ""):
        raise HTTPException(status_code=404, detail="图谱不存在")
    path = os.path.join(BASE_DIR, "disease_atlases", filename)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="图谱不存在")
    return FileResponse(path, media_type="image/png")


app.include_router(auth_router)
app.include_router(disease_router)
app.mount("/market-api", market_app)

NHI_DICT, _NHI_INDEX, _NHI_ALIAS, _NHI_ALIAS_NAME, _NHI_NORM, _NHI_NORM_NAME = {}, {}, {}, {}, {}, {}
_NHI_BASE = {}   # 去掉末端剂型词后的药名 -> [完整键]，用于跨剂型查找

# 剂型词尾：只用于「把药名末尾的剂型剥掉再比」，不参与建库
_FORM_WORD_RE = re.compile(
    r"(?:口服溶液剂|口服混悬剂|干混悬剂|口服液体剂|注射剂|注射液|滴眼剂|滴鼻剂|滴耳剂|喷雾剂|"
    r"气雾剂|凝胶剂|洗剂|搽剂|栓剂|散剂|丸剂|片剂|胶囊剂|颗粒剂|糖浆剂|胶剂|膏剂|贴剂|膜剂|"
    r"涂剂|糊剂|软胶囊|硬胶囊|胶丸|滴丸|口服液|颗粒|胶囊|片|丸|散|膏|栓|贴|酊|露|茶|酒|锭|丹|曲|饮)$"
)


def _norm_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", text)


def _base_name(value: str) -> str:
    """去掉药名末尾的剂型词：金莲花片 -> 金莲花；金莲花 -> 金莲花。"""
    text = _norm_key(re.sub(r"[（(][^）)]*[）)]", "", str(value or "")))
    return _FORM_WORD_RE.sub("", text) or text


def _load_dict():
    global NHI_DICT, _NHI_INDEX, _NHI_ALIAS, _NHI_ALIAS_NAME, _NHI_NORM, _NHI_NORM_NAME
    if os.path.exists("nhi_dictionary.json"):
        with open("nhi_dictionary.json", "r", encoding="utf-8") as f: NHI_DICT = json.load(f)
        for k, value in NHI_DICT.items():
            name = k.split("|")[0] if "|" in k else k
            _NHI_INDEX.setdefault(name, []).append(k)
            _NHI_NORM[_norm_key(k)] = k
            _NHI_NORM_NAME.setdefault(_norm_key(name), []).append(k)
            _NHI_BASE.setdefault(_base_name(name), []).append(k)
            form = value.get("dosage_form", "") if isinstance(value, dict) else ""
            for alias in (value.get("aliases", []) if isinstance(value, dict) else []):
                alias_name = str(alias).strip()
                if alias_name:
                    _NHI_ALIAS.setdefault(_norm_key(f"{alias_name}|{form}"), k)
                    _NHI_ALIAS_NAME.setdefault(_norm_key(alias_name), []).append(k)
            for alias_key in (value.get("alias_keys", []) if isinstance(value, dict) else []):
                alias_key = str(alias_key).strip()
                if alias_key:
                    _NHI_ALIAS.setdefault(_norm_key(alias_key), k)



_load_dict()
_save_lock = asyncio.Lock()
_GLOBAL_QUERY_SEM = asyncio.Semaphore(max(1, int(os.getenv("QUERY_GLOBAL_CONCURRENCY", "1"))))

@app.on_event("startup")
def startup():
    init_db()
    try:
        from market_module.models import MarketBase, engine as market_engine
        MarketBase.metadata.create_all(bind=market_engine)
    except Exception as exc:  # noqa: BLE001
        logger.warning("市场库初始化失败: %s", exc)
    try:
        with SessionLocal() as s:
            cutoff = datetime.now() - timedelta(days=AUDIT_RETENTION_DAYS)
            s.query(AuditLog).filter(AuditLog.created_at < cutoff).delete(synchronize_session=False)
            s.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("清理过期审计日志失败: %s", exc)
    # 启动就把没入库的草稿全清掉：草稿只服务当前这次查询
    _cleanup_drafts(all_drafts=True)


@app.on_event("shutdown")
def shutdown():
    try:
        cde_source.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("关闭浏览器失败: %s", exc)


def _normalize_dosage_form(raw_form: str) -> str:
    if not raw_form: return ""
    if "注射" in raw_form or "针" in raw_form: return "注射剂"
    if "片" in raw_form: return "片剂"
    if "胶囊" in raw_form: return "胶囊"
    if "口服液" in raw_form or "液体" in raw_form: return "口服液体剂"
    if "颗粒" in raw_form: return "颗粒剂"
    if "乳膏" in raw_form or "软膏" in raw_form: return "软膏剂"
    if "植入" in raw_form or raw_form.strip() == "装置": return "植入剂"
    return raw_form.strip()

def _match_nhi(generic_name: str, dosage_form: str = ""):
    if not generic_name or not NHI_DICT: return None
    raw_name = str(generic_name).strip()
    norm_name = _norm_key(raw_name)
    clean_form = _normalize_dosage_form(dosage_form)

    if clean_form:
        exact_key = f"{raw_name}|{clean_form}"
        if exact_key in NHI_DICT: return NHI_DICT[exact_key]
        norm_key = f"{norm_name}|{_norm_key(clean_form)}"
        if norm_key in _NHI_NORM: return NHI_DICT[_NHI_NORM[norm_key]]
        if norm_key in _NHI_ALIAS: return NHI_DICT[_NHI_ALIAS[norm_key]]

    # 旧名/别名查询：只在唯一命中时返回，避免一个旧名跨多个剂型被乱配
    alias_keys = _NHI_ALIAS_NAME.get(norm_name, [])
    if len(set(alias_keys)) == 1:
        return NHI_DICT[alias_keys[0]]

    for k, v in NHI_DICT.items():
        if _norm_key(k.split("|")[0]) == norm_name: return v

    # 跨剂型：药名末尾剂型不同也认（查「金莲花胶囊」→ 命中「金莲花片|片、胶囊、颗粒…」）
    base_keys = _NHI_BASE.get(_base_name(raw_name)) or []
    if base_keys:
        want = _norm_key(dosage_form).rstrip("剂")
        if want:
            for k in base_keys:
                forms = [f.strip() for f in re.split(r"[、,，/]", str(NHI_DICT[k].get("dosage_form") or "")) if f.strip()]
                if want in {_norm_key(f).rstrip("剂") for f in forms}:
                    return NHI_DICT[k]
        if len(base_keys) == 1:
            return NHI_DICT[base_keys[0]]

    clean_name = re.sub(r'[（(].*?[）)]', '', raw_name).strip()
    for k, v in NHI_DICT.items():
        dict_name = re.sub(r'[（(].*?[）)]', '', k.split("|")[0]).strip()
        if clean_name in dict_name or dict_name in clean_name: return v
    return None


def _term_in_text(term: str, text: str) -> bool:
    term = str(term or "").strip()
    if not term:
        return False
    if re.fullmatch(r"[A-Za-z0-9\-]+", term):
        return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", text, re.I))
    return term in text


_INSURANCE_ABBREVIATIONS = {
    "乙型肝炎": ("乙肝", "慢乙肝", "慢性乙型肝炎", "慢性乙肝", "乙型病毒性肝炎"),
    "慢性乙型肝炎": ("乙肝", "慢乙肝", "乙型肝炎", "慢性乙肝", "乙型病毒性肝炎"),
    "丙型肝炎": ("丙肝", "慢性丙型肝炎", "慢性丙肝", "丙型病毒性肝炎"),
    "慢性丙型肝炎": ("丙肝", "丙型肝炎", "慢性丙肝", "丙型病毒性肝炎"),
}


def _disease_terms(raw: str) -> set[str]:
    canonical = _normalize_disease_with_dict(raw) or str(raw or "").strip()
    terms = {canonical, str(raw or "").strip()}
    for alias in DISEASE_ALIASES.get(canonical, []):
        terms.add(alias)
    for term in list(terms):
        terms.update(_INSURANCE_ABBREVIATIONS.get(term, ()))
    return {t for t in terms if t}


def _resolve_brand(base_brand: str, ind_brand: str) -> str:
    base = str(base_brand or "").strip()
    ind = str(ind_brand or "").strip()
    if not ind:
        return base
    if not base:
        return ind
    # 已有产品品牌优先；只在产品品牌为空时使用适应症品牌
    return base


def _display_indication(raw: str) -> tuple[str, str]:
    """返回 (展示用大类, 细分)。哮喘按大类展示，但保留 SEA/过敏性等细分。"""
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    if not text:
        return "", ""
    # 非小细胞肺癌/小细胞肺癌必须保留区分：别名字典会把两者都归一成“肺癌”
    if "非小细胞肺癌" in text:
        return "非小细胞肺癌", ""
    if "小细胞肺癌" in text:
        return "小细胞肺癌", ""
    specific = _normalize_disease_with_dict(text) or text
    upper = specific.upper()
    if "哮喘" in specific or "SEA" in upper or "ASTHMA" in upper:
        return "哮喘", specific
    if "COPD" in upper or "慢性阻塞" in specific or "慢阻肺" in specific:
        return "慢性阻塞性肺疾病", ""
    if "CRSWNP" in upper or "慢性鼻窦炎伴鼻息肉" in specific:
        return "慢性鼻窦炎伴鼻息肉", ""
    if "EGPA" in upper or "嗜酸性肉芽肿" in specific:
        return "嗜酸性肉芽肿性多血管炎", ""
    return specific, ""


_SUBTYPE_HEADING = {"适应症", "功能主治", "联合治疗", "单药治疗", "用法用量", "治疗方案"}
_SUBTYPE_BRACKET_RE = re.compile(r"[【\[]([^】\]]{2,30})[】\]]")
_SUBTYPE_SUFFIX = re.compile(r"癌|瘤|病|炎|哮喘|息肉|综合征|肌无力|感染")
_STAGING_PREFIX = (
    "复发或转移性", "不可切除或转移性", "局部晚期或转移性", "转移性", "复发性",
    "局部晚期", "晚期", "早期", "不可切除", "不可手术切除", "经典型", "围术期", "新辅助", "辅助",
)
# (匹配, 最简简称, 分型) —— 只做结构性的“大类/细分”，不是完整同义词
_CONCISE_RULES = (
    (r"非鳞状非小细胞肺癌", "肺癌", "非鳞状非小细胞肺癌"),
    (r"鳞状非小细胞肺癌", "肺癌", "鳞状非小细胞肺癌"),
    (r"非小细胞肺癌", "肺癌", "非小细胞肺癌"),
    (r"小细胞肺癌", "肺癌", "小细胞肺癌"),
    (r"肝细胞癌", "肝癌", "肝细胞癌"),
    (r"三阴性乳腺癌", "乳腺癌", "三阴性乳腺癌"),
    (r"食管鳞状细胞癌", "食管癌", "食管鳞状细胞癌"),
    (r"胃(?:或|及)胃食管(?:交界处|结合部)腺癌", "胃癌", "胃或胃食管结合部腺癌"),
    (r"过敏性哮喘", "哮喘", "过敏性哮喘"),
    (r"重度[^，。；]{0,12}哮喘", "哮喘", ""),
)
_QUALIFIER_HINTS = (("术前", "术前"), ("术后", "术后"), ("新辅助", "新辅助"), ("围术期", "围术期"), ("辅助", "辅助"))


def _split_short_subtype(raw: str, full: str = "") -> tuple[str, str]:
    """把适应症拆成“最简简称 + 分型”。

    分型候选：全文【】/[] 里的病名、原文中的细分写法、术前/术后/新辅助等时机；
    简称取最简大类（肺癌/肝癌/胃癌…），分型保留细分（非小细胞肺癌/肝细胞癌…）。
    """
    text = re.sub(r"\s+", "", str(raw or ""))
    if not text:
        return "", ""
    full_text = re.sub(r"\s+", "", str(full or ""))
    candidates = []
    for m in _SUBTYPE_BRACKET_RE.finditer(full_text):
        inner = m.group(1).strip()
        if inner in _SUBTYPE_HEADING or not _SUBTYPE_SUFFIX.search(inner):
            continue
        candidates.append(inner)
        break

    short = text
    matched = False
    if INDICATION_DICTS:
        for pattern, concise, sub in _CONCISE_RULES:
            if re.search(pattern, text):
                short, matched = concise, True
                if sub:
                    candidates.append(sub)
                break
        if not matched:
            for pattern, concise, sub in _CONCISE_RULES:
                if re.search(pattern, full_text):
                    short, matched = concise, True
                    if sub:
                        candidates.append(sub)
                    break

    if text != short and _SUBTYPE_SUFFIX.search(text):
        candidates.append(text)
    if full_text and short:
        for m in re.finditer(rf"([\u4e00-\u9fa5A-Za-z0-9\-]{{2,12}}?{re.escape(short)})", full_text):
            phrase = m.group(1)
            for marker in ("本品", "适用于", "用于", "治疗", "联合", "的"):
                idx = phrase.rfind(marker)
                if idx >= 0:
                    phrase = phrase[idx + len(marker):]
            phrase = re.sub(r"^[ⅠⅡⅢⅣIVXivx0-9A-Za-z\-]+期", "", phrase)
            if (len(phrase) > len(short) and _SUBTYPE_SUFFIX.search(phrase)
                    and not re.search(r"患者|成人|儿童", phrase)):
                candidates.append(phrase)
                break

    for word, label in _QUALIFIER_HINTS:
        if re.search(word, text) or re.search(word, full_text):
            candidates.append(label)
            break

    for prefix in _STAGING_PREFIX:
        if short.startswith(prefix):
            short = short[len(prefix):]
            break

    cleaned = []
    for cand in candidates:
        cand = re.sub(r"^[、，,或和及\s]+", "", str(cand or "").strip())
        for _ in range(2):
            cand = re.sub(r"^[ⅠⅡⅢⅣIVXivx0-9A-Za-z\-]*期", "", cand)
            cand = re.sub(r"^[、，,或和及\s]+", "", cand)
        cand = cand.strip()
        if cand and cand != short and _SUBTYPE_SUFFIX.search(cand):
            cleaned.append(cand)
    best = max(cleaned, key=len) if cleaned else ""
    quals = []
    for word, label in _QUALIFIER_HINTS:
        if (word in text or word in full_text) and label not in best:
            quals.append(label)
            break
    if quals:
        best = "、".join(([best] if best else []) + quals)
    return short, best


def _derive_insurance_year(nhi_data: dict, ind_short: str, approval_date: str, is_generic: bool = False, p0_ins_year: str = "") -> str:
    """医保目录是权威来源：先匹配目录限制，不用获批时间去否定目录年份。"""
    if not nhi_data:
        return "未纳入医保"
    timeline = nhi_data.get("restriction_timeline", {})
    execution_dates = nhi_data.get("execution_dates", {})
    if not isinstance(execution_dates, dict):
        execution_dates = {}
    if not timeline:
        return "未纳入医保"

    valid_years = sorted([y for y in timeline.keys() if y.isdigit()], key=int)
    if not valid_years:
        return "未纳入医保"

    app_year = 0
    if approval_date:
        m = re.search(r"(\d{4})", str(approval_date))
        if m:
            app_year = int(m.group(1))

    terms = _disease_terms(ind_short)
    for year in valid_years:
        restriction = re.sub(r"\s+", "", str(timeline.get(year, "")))
        if restriction == "无限制":
            # 无限制只代表目录没限定；没有获批时间时不能硬套
            if app_year and int(year) >= app_year:
                return execution_dates.get(year, year)
            continue
        if any(_term_in_text(term, restriction) for term in terms):
            return execution_dates.get(year, year)
    return "未纳入医保"


def _insurance_result(nhi_data: dict, ind_full: str, ind_name: str,
                      approval_date: str = "") -> str:
    """这个适应症进医保的状态文字：哪年进的、有没有退出。

    输出形如 `2024年进入` / `2021年进入，2026年退出` / `未纳入`。
    只保留这一个字段（日期不再单独出，避免两个字段打架）。
    """
    if not nhi_data:
        return "未纳入"
    timeline = nhi_data.get("restriction_timeline", {})
    if not isinstance(timeline, dict) or not timeline:
        return "未纳入"

    years = sorted([int(y) for y in timeline if str(y).isdigit()])
    if not years:
        return "未纳入"

    full = str(ind_full or "")
    short = str(ind_name or "")
    app_m = re.search(r"(\d{4})", str(approval_date or ""))
    app_year = int(app_m.group(1)) if app_m else 0
    present: list[int] = []
    for year in years:
        raw = re.sub(r"\s+", "", str(timeline.get(str(year), "")))
        # 「无限制」只覆盖该年 1 月 1 日之前已获批的适应症；
        # 后来新批的适应症不能靠历史年份的「无限制」追溯回首次进目录年。
        if raw in ("无限制", "无限"):
            if app_year and app_year < year:
                present.append(year)
            continue
        clauses = _restriction_clauses(timeline.get(str(year), ""))
        # 先用完整适应症匹配；完整文本匹配不到，再用简称兜底。
        matched = any(_clause_matches_indication(c, full, "") for c in clauses)
        if not matched and short:
            matched = any(_clause_matches_indication(c, full, short) for c in clauses)
        if matched:
            present.append(year)

    if not present:
        return "未纳入"
    first, last = present[0], present[-1]
    if last >= max(years):
        return f"{first}年进入"
    return f"{first}年进入，{last + 1}年退出"


def _restriction_clauses(restriction: str) -> list[str]:
    text = re.sub(r"^限\s*[：:]?", "", str(restriction or "").strip())
    if not text:
        return []
    if re.search(r"(?<!\d)1\s*[.、]", text):
        parts = re.split(r"(?=\d+\s*[.、])", text)
    else:
        parts = re.split(r"[；;]", text)
    return [p.strip() for p in parts if p.strip()]


_GENERIC_DISEASE_NAMES = {"肺癌", "恶性肿瘤", "皮炎"}


def _status_terms(full: str, short: str = "") -> list[str]:
    """从适应症原文+简称里抽取能用于匹配医保限制的病名。

    以前只认十几个写死的癌种，导致特应性皮炎、宫颈癌、视神经脊髓炎这类
    明明在目录里的适应症全部显示“未纳入”。现在改为三层：
    1) 历史硬编码关键词（保留原有胃/食管特判）
    2) 简称走医学别名字典（`_disease_terms`，覆盖哮喘、结节性痒疹等）
    3) 全文扫描别名字典 + 通用“…癌/…瘤”兜底（覆盖宫颈癌等未收录病名）
    """
    terms = []
    for key in ("霍奇金", "尿路上皮", "非小细胞肺癌", "小细胞肺癌", "肝细胞癌", "微卫星", "鼻咽"):
        if key in full:
            terms.append(key)
    # “胃或胃食管”里的“食管”不是食管癌，不能把胃癌匹配成食管癌
    if "胃或胃食管" in full or "胃及胃食管" in full:
        terms.append("胃")
    else:
        if "食管" in full:
            terms.append("食管")
        if "胃" in full:
            terms.append("胃")

    if short:
        terms.extend(_disease_terms(short))

    if INSURANCE_ALIASES:
        for canonical, aliases in DISEASE_ALIASES.items():
            if canonical in _GENERIC_DISEASE_NAMES:
                continue
            if canonical in full or any(alias in full for alias in aliases):
                terms.append(canonical)

    for match in re.finditer(r"[\u4e00-\u9fa5]{2,9}(?:癌|淋巴瘤|白血病|骨髓瘤|肉瘤)", full):
        terms.append(match.group(0))

    seen, result = set(), []
    for term in terms:
        if term and term not in seen:
            seen.add(term)
            result.append(term)
    return result


def _clause_conflicts(clause: str, full: str) -> bool:
    """病名相同但限定词冲突时不算同一条适应症。

    只做“原文明确写了两边”的互斥判断，宁缺毋滥：
    - 鳞状 / 非鳞状 互斥；
    - 联合维迪西妥或 HER2 的新适应症，旧条款不含 HER2 就不是同一条。
    """
    c, f = str(clause), str(full)
    # 早期 vs 晚期/转移 互斥：瑞波西利的「早期乳腺癌」不能被 2024 年
    # 「局部晚期或转移性乳腺癌」那条条款命中（2026 年条款里两者都有，不算冲突）
    f_early = "早期" in f and "晚期" not in f
    c_early = "早期" in c and "晚期" not in c
    f_late = "晚期" in f or "转移性" in f
    c_late = "晚期" in c or "转移性" in c
    if f_early and c_late and not c_early:
        return True
    if f_late and c_early and not c_late:
        return True
    f_nonsq = "非鳞" in f
    f_sq = ("鳞状" in f or "鳞癌" in f) and not f_nonsq
    c_nonsq = "非鳞" in c
    c_sq = ("鳞状" in c or "鳞癌" in c) and not c_nonsq
    if f_nonsq and c_sq:
        return True
    if f_sq and c_nonsq:
        return True
    if "维迪西妥" in f or "HER2" in f.upper():
        if not ("维迪西妥" in c or "HER2" in c.upper()):
            return True
    return False


def _clause_matches_indication(clause: str, full: str, short: str = "") -> bool:
    terms = _status_terms(full, short)
    # 先用「最具体的病名」匹配：全称里既有「乳腺癌」又有「早期乳腺癌」时，
    # 只认「早期乳腺癌」，否则会被 2024 年那条「晚期乳腺癌」条款误中
    specific = [t for t in terms if not any(t != o and t in o for o in terms)]
    # 先拿最具体的病名匹配；匹配不上再退回全部词（避免「治疗的套细胞淋巴瘤」这种长词卡死）
    if not any(term in clause for term in specific) and not any(term in clause for term in terms):
        return False
    if _clause_conflicts(clause, full):
        return False
    if "小细胞肺癌" in full and "非小细胞肺癌" not in full and "非小细胞肺癌" in clause:
        return False
    if "非小细胞肺癌" in full and "非小细胞肺癌" not in clause and "小细胞肺癌" in clause:
        return False
    if "非小细胞肺癌" in full:
        if "既往接受过" in full and "既往" not in clause:
            return False
        if ("新辅助" in full or "可切除" in full or "围术期" in full):
            if not any(x in clause for x in ("新辅助", "可切除", "围术期", "辅助治疗")):
                return False
    if "食管" in full:
        if "既往" in full and "既往" not in clause:
            return False
        if "一线" in full and "既往" not in full and ("既往" in clause or "进展" in clause):
            return False
    if "一线" in full and "一线" not in clause:
        return False
    # 联合方案不能套用只写“既往治疗失败”的单药条款（奥拉帕利前列腺癌联合/单药）
    if (
        "联合" in full
        and "联合" not in clause
        and "既往治疗" in clause
        and "既往" not in full
    ):
        return False
    return True


def _insurance_status_text(nhi_data: dict, ind_full: str, ind_short: str) -> str:
    """逐年匹配医保目录，输出“2021年进入，2026年退出”。

    只是 `_insurance_result` 的文本部分（保留旧签名给老调用方/测试用），
    日期和文字必须同源，避免再出现「日期 2024、文字 2022」。
    """
    return _insurance_result(nhi_data, ind_full, ind_short)


def _indication_text_key(value) -> str:
    return re.sub(r"[\s（）()]+", "", str(value or ""))


_SHORT_BAD_PREFIXES = ("联合", "单药", "本品", "适用于", "用于", "至少经过")
_SHORT_BAD_TOKENS = ("患者", "联用", "Keytruda", "鳞状", "腺癌", "细胞癌", "结合部", "非鳞状")


def _is_bad_short(short: str) -> bool:
    """简称是否是碎片/长句；用于回填时判断要不要用新值覆盖旧值。"""
    text = str(short or "").strip()
    if not text or len(text) > 20:
        return True
    if text in {"疾病", "病情", "病变"} or text.endswith("高疾病") or text.startswith(("在常规治疗", "适用于降低")):
        return True
    if text.startswith(_SHORT_BAD_PREFIXES):
        return True
    return any(token in text for token in _SHORT_BAD_TOKENS)


def _is_bad_subtype(subtype: str) -> bool:
    text = str(subtype or "").strip()
    if not text:
        return False
    return len(text) > 30 or text.startswith(("降低存在", "适用于", "用于")) or any(
        token in text for token in ("患者", "联用")
    )


def _save_rows(name: str, rows: list) -> list:
    with SessionLocal() as s:
        seen = set()
        touched = set()
        for row in rows:
            for k, v in row.items():
                if isinstance(v, str):
                    v = re.sub(r'[\x00-\x1F\x7F]', '', v).strip()
                    if k == "brand_name" and re.search(r'[^\w\u4e00-\u9fa5®™\-\s]', v): v = ""
                    if k == "manufacturer":
                        v = normalize_manufacturer(v)
                    if k == "specification":
                        v = normalize_specification(v)
                    row[k] = v

            k = (row.get("generic_name",""), row.get("brand_name",""), row.get("manufacturer",""),
                 row.get("dosage_form",""), row.get("specification",""),
                 row.get("indication_short",""), row.get("indication_subtype",""),
                 _indication_text_key(row.get("indication_full")))
            if k in seen: continue
            seen.add(k)
            
            ex = s.query(Drug).filter(
                Drug.generic_name==k[0], Drug.brand_name==k[1], Drug.manufacturer==k[2],
                Drug.dosage_form==k[3], Drug.specification==k[4],
                Drug.indication_short==k[5], Drug.indication_subtype==k[6],
                Drug.indication_full == row.get("indication_full", "")
            ).first()
            
            if not ex:
                # 按“通用名+厂家+剂型+规格+全文”找已有行：简称改了也要更新旧行，而不是新建重复行
                target_text = _indication_text_key(row.get("indication_full"))
                if target_text:
                    # 只按「通用名+商品名+厂家」+ 适应症全文判重：
                    # 剂型/规格是后补的（网搜建档会补上），不能因为它们变了就再插一行
                    candidates = s.query(Drug).filter(
                        Drug.generic_name == k[0], Drug.brand_name == k[1], Drug.manufacturer == k[2],
                    ).all()
                    # 优先匹配待审核行，其次才是已入库行
                    candidates.sort(key=lambda item: 0 if item.status == "DRAFT" else 1)
                    for candidate in candidates:
                        if _indication_text_key(candidate.indication_full) == target_text:
                            ex = candidate
                            break

            if ex:
                # 已入库行：只修复明显不合格的适应症简称，完整原文不动
                old_short = str(ex.indication_short or "").strip()
                new_short = str(row.get("indication_short") or "").strip()
                bad_old = _is_bad_short(old_short)
                if (ex.status == "APPROVED" and row.get("_llm_indication") and LLM_OVERWRITE_APPROVED
                        and new_short and not _is_bad_short(new_short)):
                    ex.indication_short = new_short
                    ex.indication_subtype = str(row.get("indication_subtype") or "").strip()
                elif ex.status == "APPROVED" and bad_old and new_short and not _is_bad_short(new_short):
                    ex.indication_short = new_short
                elif ex.status == "DRAFT" and row.get("_llm_indication") and new_short and not _is_bad_short(new_short):
                    # 大模型归一的结果：DRAFT 行直接采用（包括把“全身型重症肌无力”改成“重症肌无力”）
                    ex.indication_short = new_short
                    ex.indication_subtype = str(row.get("indication_subtype") or "").strip()
                elif ex.status == "DRAFT":
                    # 待审核行：旧值是碎片/长句时用新值覆盖；旧值已经合格就不动
                    if new_short and (not old_short or bad_old) and not _is_bad_short(new_short):
                        ex.indication_short = new_short
                    old_sub = str(ex.indication_subtype or "").strip()
                    new_sub = str(row.get("indication_subtype") or "").strip()
                    if new_sub and (not old_sub or _is_bad_subtype(old_sub)):
                        ex.indication_subtype = new_sub
                    elif old_sub and _is_bad_subtype(old_sub) and not new_sub:
                        ex.indication_subtype = ""

                # 其余已有行只补空字段，绝不用新值覆盖已有值
                for ck, v in row.items():
                    if not hasattr(Drug, ck) or v in (None, ""):
                        continue
                    if getattr(ex, ck) in (None, ""):
                        setattr(ex, ck, v)
                if ex.status == "DRAFT":
                    ex.updated_at = datetime.now()
                touched.add(ex.id)
            else: 
                safe_row = {ck: cv for ck, cv in row.items() if hasattr(Drug, ck) and cv is not None}
                created = Drug(**safe_row)
                s.add(created)
                s.flush()
                touched.add(created.id)
        s.commit()
        # 只返回本次查询写入/命中的行：旧待审核行仍留在库里，但不混进当前结果
        results = s.query(Drug).filter(Drug.id.in_(touched)).all() if touched else []
        return [_drug_to_dict(d) for d in results]

def _clamp_drug_insurance_date(china_approval_date: str, nhi_data: dict) -> str:
    """药品进医保时间不能早于该产品上市时间。

    字典里的 first_execution_date 是**通用名**层面的（美罗华 2017 年进医保），
    但同通用名的生物类似药可能 2020 年才上市——直接套用会出现"2020 上市、2017 进医保"
    这种自相矛盾。这里按上市时间往后找第一个执行年。
    """
    base = nhi_data.get("first_execution_date") or nhi_data.get("first_year", "")
    if not base or not china_approval_date:
        return base
    m_app = re.search(r"(\d{4})", str(china_approval_date))
    if not m_app:
        return base
    app_year = int(m_app.group(1))
    m_base = re.search(r"(\d{4})", str(base))
    if m_base and int(m_base.group(1)) >= app_year:
        return base

    timeline = nhi_data.get("restriction_timeline") or {}
    execution_dates = nhi_data.get("execution_dates") or {}
    years = sorted(int(y) for y in timeline if str(y).isdigit() and int(y) >= app_year)
    if years:
        first = str(years[0])
        return execution_dates.get(first, f"{first}年")
    return "未纳入医保"


def _clamp_indication_insurance_text(status: str, listing_date: str, nhi_data: dict) -> str:
    """仿制药上市晚于通用名首次进医保时，按上市后首个执行年重算进入年。

    例：替诺福韦二吡呋酯 2017 年进目录，某仿制 2024 年才上市，不能显示 2017 年进入；
    也不能像旧逻辑那样直接清空医保状态。
    """
    text = str(status or "")
    if "进入" not in text or not listing_date or not nhi_data:
        return text
    entry_m = re.search(r"(\d{4})年进入", text)
    app_m = re.search(r"(\d{4})", str(listing_date))
    if not entry_m or not app_m:
        return text
    entry_year, app_year = int(entry_m.group(1)), int(app_m.group(1))
    if entry_year >= app_year:
        return text

    execution = nhi_data.get("execution_dates") or {}
    years = sorted(
        int(y) for y in execution
        if str(y).isdigit() and int(y) >= app_year
    )
    if not years:
        return "未纳入"
    new_entry = years[0]
    exit_m = re.search(r"(\d{4})年退出", text)
    if exit_m:
        exit_year = int(exit_m.group(1))
        if new_entry >= exit_year:
            return "未纳入"
        return f"{new_entry}年进入，{exit_year}年退出"
    return f"{new_entry}年进入"


def _insurance_price_text(nhi_data: dict) -> str:
    if not nhi_data:
        return ""
    price = str(nhi_data.get("price_medical_insurance") or "").strip()
    return "" if price in {"", "*"} else price


def _ym_tuple(value):
    m = re.search(r"(\d{4})(?:[^\d]*(\d{1,2}))?", str(value or ""))
    if not m:
        return None
    year = int(m.group(1))
    month = int(m.group(2) or 1)
    if not 1900 <= year <= 2100 or not 1 <= month <= 12:
        return None
    return (year, month)


def _clamp_indication_approval_date(ind_date: str, china_date: str, country: str) -> str:
    """适应症获批不可能早于药品首次上市；早于的视为误抽，宁可不写。

    以前用上市时间兜底，会把假日期写进库；现在按方案 A 留空，前端显示“未公开”。
    """
    if country != "中国" or not ind_date or not china_date:
        return ind_date
    ind, first = _ym_tuple(ind_date), _ym_tuple(china_date)
    if not ind or not first or ind >= first:
        return ind_date
    logger.info(f"[时间校验] 适应症获批时间 {ind_date} 早于首次上市 {china_date}，留空待核实")
    return ""


def _fill_single_indication_listing_date(inds: list[dict], china_approval_date: str) -> None:
    """只有一个中国适应症且日期为空时，适应症获批时间=药品中国上市时间。"""
    date = str(china_approval_date or "").strip()
    if not date:
        return
    china_inds = [
        ind for ind in inds
        if str(ind.get("approval_country") or "中国") == "中国"
    ]
    if len(china_inds) != 1:
        return
    ind = china_inds[0]
    if ind.get("approval_date") or ind.get("_placeholder"):
        return
    ind["approval_date"] = date


def _optional_text(value) -> str:
    text = str(value or "").strip()
    return "" if text in {"未提供", "未提及", "未知", "暂无", "无"} else text


_SPEC_STOP_RE = re.compile(r"(?:用法用量|适应症|功能主治|批准文号|商品名|药品名称|规格)")


def _clean_usage_text(value) -> str:
    """说明书用法用量：解码 HTML 实体；纯英文来源不直接进中文表。"""
    text = html.unescape(str(value or ""))
    text = re.sub(r"<[^>]{1,80}>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if text and not re.search(r"[\u4e00-\u9fa5]", text) and re.search(r"[A-Za-z]{4,}", text):
        return ""
    return text


def _clean_spec_text(value, generic_name) -> str:
    """规格只留含量/包装；标签串入和明显串到别的复方成分时清掉。"""
    text = variant_normalized_name(str(value or "")).strip()
    if not text:
        return ""
    text = _SPEC_STOP_RE.split(text, maxsplit=1)[0].strip("，,；; ")
    if not text:
        return ""
    if "每片含" in text:
        generic = variant_normalized_name(str(generic_name or ""))
        generic = _FORM_WORD_RE.sub("", generic)
        body = text.split("每片含", 1)[1]
        windows = [
            generic[i:i + 3]
            for i in range(max(0, len(generic) - 2))
            if len(generic[i:i + 3]) == 3
        ]
        if windows and not any(window in body for window in windows):
            return ""
    return text


def _clean_brand_text(brand, generic_name) -> str:
    """商品名不能就是「通用名 + 剂型」这种伪商品名。"""
    text = variant_normalized_name(str(brand or "")).strip()
    if not text:
        return ""
    generic = variant_normalized_name(str(generic_name or "")).strip()
    if text == generic:
        return ""
    if generic and text.startswith(generic):
        suffix = text[len(generic):]
        if suffix and _FORM_WORD_RE.fullmatch(suffix):
            return ""
    return text


def _year_of_text(value) -> int:
    match = re.search(r"(19|20)\d{2}", str(value or ""))
    return int(match.group(0)) if match else 0


def _country_dedupe_rows(rows: list[dict]) -> list[dict]:
    """同一药品同一适应症，中国获批优先，去掉美国/海外重复行。"""
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        short = _normalize_disease_with_dict(row.get("indication_short", ""))
        # 鼻窦炎是上位名，和“慢性鼻窦炎伴鼻息肉”合并成同一组
        if short == "鼻窦炎":
            short = "慢性鼻窦炎伴鼻息肉"
        # 同一疾病的不同中文写法
        if short == "结节性瘙痒症":
            short = "结节性痒疹"
        key = (
            str(row.get("generic_name", "")).strip(),
            str(row.get("manufacturer", "")).strip(),
            short,
            str(row.get("indication_subtype") or "").strip(),
        )
        groups.setdefault(key, []).append(row)

    result = []
    for group in groups.values():
        china_rows = [r for r in group if r.get("approval_country") == "中国"]
        if china_rows:
            result.extend(china_rows)
            continue
        # 没有中国行时，海外只保留最具体的一条，避免上位名/子类重复
        result.append(max(group, key=lambda r: len(str(r.get("indication_full", "")))))
    result = _drop_covered_overseas_rows(result)
    result = _drop_web_covered_rows(result)
    return _drop_web_full_text_duplicates(result)


_OVERSEAS_DISEASE_HINTS = (
    "非小细胞肺癌", "小细胞肺癌", "霍奇金", "尿路上皮", "肝细胞癌", "食管", "鼻咽",
    "胃", "微卫星", "宫颈", "乳腺", "结直肠", "黑色素瘤", "头颈", "卵巢", "胰腺",
    "前列腺", "肾细胞", "甲状腺", "骨髓瘤", "白血病", "肉瘤", "间皮瘤", "胆道",
    "特应性皮炎", "结节性痒疹", "慢性阻塞性肺疾病", "鼻窦炎", "荨麻疹",
    "嗜酸性食管炎", "大疱性类天疱疮", "重症肌无力", "视神经脊髓炎", "IgG4",
    "银屑病", "克罗恩", "溃疡性结肠炎", "哮喘",
)


def _drop_covered_overseas_rows(rows: list[dict]) -> list[dict]:
    """海外行如果只是中国已覆盖的同一类病，或干脆是“恶性肿瘤”这种泛指，就丢掉。"""
    china_text = "".join(
        str(r.get("indication_short", "")) + str(r.get("indication_full", ""))
        for r in rows if r.get("approval_country", "中国") == "中国"
    )
    if not china_text:
        return rows
    china_subtypes = {
        str(r.get("indication_subtype") or "") for r in rows if r.get("approval_country", "中国") == "中国"
    }
    result = []
    for row in rows:
        if row.get("_placeholder"):
            # 老药线没有适应症的行：只带厂家/剂型/说明书，不能被“海外泛指”规则误删
            result.append(row)
            continue
        if row.get("approval_country", "中国") == "中国":
            result.append(row)
            continue
        subtype = str(row.get("indication_subtype") or "")
        if subtype and subtype in china_subtypes:
            continue
        short = str(row.get("indication_short", ""))
        keys = [h for h in _OVERSEAS_DISEASE_HINTS if h in short] if INDICATION_DICTS else []
        if keys and all(k in china_text for k in keys):
            continue
        if not keys and len(short) <= 6:
            continue
        result.append(row)
    return result


_DOSAGE_SUFFIX_RE = re.compile(r"(?:注射液|注射剂|片剂|片|胶囊|颗粒|口服液|滴丸|丸|散|乳膏|软膏|凝胶|喷雾剂|吸入剂|贴剂|栓|酊|膏|水|液)$")
def _generic_core(name: str) -> str:
    return _DOSAGE_SUFFIX_RE.sub("", str(name or "").strip())


def _drop_web_covered_rows(rows: list[dict]) -> list[dict]:
    """网搜产品补出来的适应症，若**同一产品**的官方档案行已覆盖，就不重复显示。

    只按「通用名 + 商品名」判重：不同商品名是不同的药（美罗华 vs 达伯华），
    原研行的适应症被生物类似药"覆盖"是常态，不能因此把它删掉。
    """
    official: dict[tuple, list[dict]] = {}
    for row in rows:
        if row.get("nhsa_pdf_url") or row.get("nhsa_ppt_url"):
            key = (_generic_core(row.get("generic_name")), str(row.get("brand_name") or "").strip())
            official.setdefault(key, []).append(row)
    if not official:
        return rows
    result = []
    for row in rows:
        if row.get("nhsa_pdf_url") or row.get("nhsa_ppt_url"):
            result.append(row)
            continue
        core = _generic_core(row.get("generic_name"))
        brand = str(row.get("brand_name") or "").strip()
        official_rows = official.get((core, brand))
        if not official_rows:
            result.append(row)
            continue
        if row.get("origin_type") == "仿制":
            result.append(row)
            continue
        short = str(row.get("indication_short") or "").strip()
        subtype = str(row.get("indication_subtype") or "").strip()
        if subtype:
            official_subtypes = {str(r.get("indication_subtype") or "").strip() for r in official_rows}
            if subtype in official_subtypes:
                logger.info(f"[去重] 网搜分型已被官方档案覆盖: {row.get('generic_name')} / {short}-{subtype}")
                continue
        variants = [short, *DISEASE_VARIANTS.get(short, ())]
        text = "".join(
            str(r.get("indication_full") or "") + str(r.get("indication_short") or "")
            for r in official_rows
        )
        if any(v and v in text for v in variants):
            logger.info(f"[去重] 网搜适应症已被官方档案覆盖: {row.get('generic_name')} / {short}")
            continue
        result.append(row)
    return result


def _full_text_key(value) -> str:
    text = str(value or "")
    text = re.sub(r"^(?:本品)?(?:适用于|用于)?", "", text)
    return re.sub(r"[\s（）()：:，,。.;；·]+", "", text)


def _drop_web_full_text_duplicates(rows: list[dict]) -> list[dict]:
    """同一段适应症全文：有官方档案的行优先，去掉网搜补出来的同文行。

    网搜兜底偶尔会为同一通用名造出品牌/厂家略有出入的“幻影产品”，
    它的适应症全文与官方 PDF 行只差“本品”之类的字面差异。
    没有官方档案的网搜行之间也按同一段全文去重；同一适应症重复时保留
    日期最新的一条（官方来源优先）。
    """
    official = set()
    for row in rows:
        key = _full_text_key(row.get("indication_full"))
        if len(key) >= 6 and (row.get("nhsa_pdf_url") or row.get("nhsa_ppt_url")):
            official.add(key)
    filtered = []
    for row in rows:
        if row.get("origin_type") == "仿制":
            filtered.append(row)
            continue
        key = _full_text_key(row.get("indication_full"))
        if (len(key) >= 6 and key in official
                and not (row.get("nhsa_pdf_url") or row.get("nhsa_ppt_url"))):
            continue
        filtered.append(row)

    groups: dict[tuple, list[int]] = {}
    for idx, row in enumerate(filtered):
        if row.get("origin_type") == "仿制":
            continue
        full_key = _full_text_key(row.get("indication_full"))
        if len(full_key) < 6:
            continue
        group_key = (
            _generic_core(row.get("generic_name")),
            str(row.get("brand_name") or "").strip(),
            str(row.get("manufacturer") or "").strip(),
            str(row.get("approval_country") or ""),
            full_key,
        )
        groups.setdefault(group_key, []).append(idx)

    drop: set[int] = set()
    for idxs in groups.values():
        if len(idxs) < 2:
            continue
        keep = max(
            idxs,
            key=lambda i: (
                1 if (filtered[i].get("nhsa_pdf_url") or filtered[i].get("nhsa_ppt_url")) else 0,
                str(filtered[i].get("indication_approval_date")
                    or filtered[i].get("approval_date") or ""),
            ),
        )
        drop.update(i for i in idxs if i != keep)
    return [row for idx, row in enumerate(filtered) if idx not in drop]


def _merge_spec_rows(rows: list[dict]) -> list[dict]:
    """不分规格建档：同产品/同适应症的多条行合并规格，不合并成多个产品。"""
    merged: dict[tuple, dict] = {}
    order: list[tuple] = []
    for row in rows or []:
        key = (
            str(row.get("generic_name") or ""),
            str(row.get("brand_name") or ""),
            str(row.get("manufacturer") or ""),
            str(row.get("dosage_form") or ""),
            str(row.get("indication_short") or ""),
            str(row.get("indication_subtype") or ""),
            str(row.get("indication_full") or ""),
            str(row.get("approval_country") or ""),
        )
        if key not in merged:
            merged[key] = dict(row)
            order.append(key)
            continue
        base = merged[key]
        parts = []
        for spec in re.split(
            r"[；;，,]+",
            f"{base.get('specification') or ''}；{row.get('specification') or ''}",
        ):
            spec = spec.strip()
            if spec and spec not in parts:
                parts.append(spec)
        if parts:
            base["specification"] = "；".join(parts)
    return [merged[k] for k in order]


def flatten_to_rows(data: dict) -> list:
    rows = []
    generic_name = data.get("generic_name", "")
    for product in data.get("products", []):
        if product.get("approval_status") == "未上市": continue
        
        is_generic = product.get("origin_type") == "仿制"
        has_nhsa_file = bool(product.get("nhsa_pdf_url") or product.get("nhsa_ppt_url"))
        
        local_nhi = _match_nhi(product.get("generic_name", generic_name), product.get("dosage_form", "")) if (not is_generic or has_nhsa_file) else None
        target_nhi = local_nhi
        if is_generic and not has_nhsa_file:
            target_nhi = _match_nhi(product.get("generic_name", generic_name))
            
        nhi_for_base = target_nhi or local_nhi
        p0_ins_year = ""
        if is_generic and nhi_for_base:
            p0_ins_year = nhi_for_base.get("first_execution_date") or nhi_for_base.get("first_year", "")

        inds = [
            ind for ind in product.get("indications", [])
            if _optional_text(ind.get("indication_short")) or _optional_text(ind.get("indication_full"))
        ]
        _fill_single_indication_listing_date(inds, str(product.get("china_approval_date") or ""))
        
        # 死律执行：查字典，找最早进医保的适应症，用药品上市时间给它补齐获批时间
        if target_nhi and product.get("china_approval_date"):
            timeline = target_nhi.get("restriction_timeline", {})
            valid_years = sorted([y for y in timeline.keys() if y.isdigit()], key=int)
            if valid_years:
                earliest_year = valid_years[0]
                earliest_restriction = timeline[earliest_year]
                for ind in inds:
                    ind_name_check = re.sub(r'[（(][^）)]*[）)]', '', ind.get("indication_short", "")).strip()
                    if earliest_restriction == "无限制" or (ind_name_check and ind_name_check in earliest_restriction):
                        if not ind.get("approval_date"):
                            # 方案 A：没有可靠日期就留空，不再用首次上市时间兜底
                            logger.info(
                                f"[时间兜底] {product.get('generic_name')} 适应症缺获批时间，按方案 A 留空待核实。"
                            )
                        break

        display_info = []
        for ind in inds:
            if ind.get("_llm_normalized") and ind.get("indication_short"):
                display_info.append((
                    str(ind.get("indication_short") or "").strip(),
                    str(ind.get("indication_subtype") or "").strip(),
                ))
                continue
            raw_ind_name = re.sub(r'^(降低|存在|疾病进展|风险的)+', '', ind.get("indication_short", "")).strip()
            raw_ind_name = re.sub(r'[（(][^）)]*[）)]', '', raw_ind_name).strip()
            display_info.append(_split_short_subtype(raw_ind_name, ind.get("indication_full", "")))

        processed_inds = []
        for idx, ind in enumerate(inds):
            ind_name, ind_subtype = display_info[idx]
            match_name = ind_name
            if ind.get("brand_override") and ind.get("brand_name"):
                row_brand = ind["brand_name"]
            else:
                row_brand = _resolve_brand(product.get("brand_name", ""), ind.get("brand_name", ""))
            country = ind.get("approval_country", "中国")
            
            # 医保是中国医保；海外获批适应症不参与中国医保年份匹配
            # 适应症进医保只留「状态文字」一个字段：哪年进的、有没有退出
            if country != "中国":
                ind_ins_status = "不适用"
            else:
                nhi_obj = target_nhi if (is_generic and not has_nhsa_file) else local_nhi
                ind_ins_status = (_insurance_result(
                                      nhi_obj, ind.get("indication_full", ""), match_name,
                                      ind.get("approval_date", ""))
                                  if nhi_obj else "未纳入")
                if is_generic and not has_nhsa_file and nhi_obj:
                    ind_ins_status = _clamp_indication_insurance_text(
                        ind_ins_status, product.get("china_approval_date", ""), nhi_obj
                    )
            
            processed_inds.append({
                "ind": ind, "ind_name": ind_name, "ind_subtype": ind_subtype,
                "brand_name": row_brand, "country": country,
                "ind_ins_status": ind_ins_status,
                "_llm_indication": bool(ind.get("_llm_normalized")),
            })

        # 👇 移除了 market_data 组装
        product_generic = variant_normalized_name(
            str(product.get("generic_name") or generic_name)
        )
        raw_spec = str(product.get("specification") or "")
        cleaned_spec = _clean_spec_text(raw_spec, product_generic)
        base_notes = str(product.get("data_note") or "").strip()
        if raw_spec.strip() and not cleaned_spec:
            base_notes = "；".join(x for x in (base_notes, "规格与其他成分不一致，已留空") if x)
        base = {
            "generic_name": product_generic, "drug_type": data.get("drug_type", ""),
            "brand_name": _clean_brand_text(product.get("brand_name", ""), product_generic),
            "manufacturer": variant_normalized_name(product.get("manufacturer", "")),
            "origin_type": product.get("origin_type", ""), 
            "china_approval_date": product.get("china_approval_date", ""),
            "specification": cleaned_spec, "packaging_spec": product.get("packaging_spec", ""),
            "dosage_form": product.get("dosage_form", ""),
            "price_market": product.get("price_market", ""),
            "price_insurance": _insurance_price_text(nhi_for_base),
            "origin_region": product.get("origin_region", ""),
            "nhsa_pdf_url": product.get("nhsa_pdf_url", ""),
            "nhsa_ppt_url": product.get("nhsa_ppt_url", ""),
            "manual_url": product.get("manual_url", ""),
            "data_note": base_notes,
            "insurance_category": nhi_for_base.get("insurance_category", "") if nhi_for_base else "",
            "insurance_restriction": nhi_for_base.get("latest_restriction", "") if nhi_for_base else "",
            "drug_insurance_date": _clamp_drug_insurance_date(
                product.get("china_approval_date", ""), nhi_for_base
            ) if nhi_for_base else "未纳入医保",
            "fetch_time": data.get("fetch_time", "")
        }

        for pi in processed_inds:
            ind = pi["ind"]
            ind_name = variant_normalized_name(pi["ind_name"])
            ind_subtype = variant_normalized_name(pi["ind_subtype"])
            row_brand = _clean_brand_text(pi["brand_name"], product_generic)
            country = pi["country"]
            ind_full = variant_normalized_name(ind.get("indication_full", ""))
            if country == "中国" and ind_full and not re.search(r"[\u4e00-\u9fa5]", ind_full):
                continue
            nhi_for_status = local_nhi or target_nhi
            # 状态文字直接用上面那一次判断的结果（不再单独算一遍，否则会和日期对不上）
            ind_ins_status = pi.get("ind_ins_status") or "未纳入"
            if country != "中国":
                ind_ins_status = "不适用"
            elif ind_ins_status != "未纳入" and nhi_for_status:
                catalog_type = nhi_for_status.get("catalog_type", "基本医保")
                type_label = "商保创新药" if catalog_type == "商业健康保险创新药" else "基本医保"
                ind_ins_status = f"{ind_ins_status}（{type_label}）"
            
            guidelines = ind.get("guidelines", [])
            g_names = " / ".join([g.get("name", "") for g in guidelines if g.get("name")])
            g_recs = " / ".join([g.get("recommendation", "") for g in guidelines if g.get("recommendation")])
            raw_dosage = _optional_text(ind.get("dosage_full") or ind.get("dosage", ""))
            full_dosage = _clean_usage_text(raw_dosage)
            usage_cleared = bool(raw_dosage and not full_dosage)
            ind_approval = _clamp_indication_approval_date(
                ind.get("approval_date", ""), base.get("china_approval_date", ""), country
            )
            ind_approval_source = str(ind.get("approval_source") or "") if ind_approval else ""
            row_listing = base.get("china_approval_date", "")
            listing_year = _year_of_text(row_listing)
            ins_year = _year_of_text(ind_ins_status)
            notes = str(base.get("data_note") or "").strip()
            if usage_cleared:
                notes = "；".join(x for x in (notes, "英文用法用量已留空") if x)
            raw_row_spec = str(ind.get("specification") or "")
            if raw_row_spec.strip():
                row_spec = _clean_spec_text(raw_row_spec, product_generic)
                if not row_spec:
                    notes = "；".join(x for x in (notes, "规格与其他成分不一致，已留空") if x)
            else:
                row_spec = base.get("specification", "")
            old_drug = bool(listing_year and listing_year < 2010)
            if country == "中国" and product.get("origin_type") == "原研" and ins_year and ind_approval:
                if _year_of_text(ind_approval) >= ins_year:
                    ind_approval = ""
                    ind_approval_source = ""
            # 2010 年前上市的老药只提示上市时间较早；具体矛盾日期按规则校验，不写成备注。
            if old_drug and "上市时间较早" not in notes:
                notes = "；".join(x for x in (notes, "该药品上市时间较早，信息需要进一步核实") if x)
            rows.append({**base,
                "brand_name": row_brand,
                "specification": normalize_specification(row_spec),
                "china_approval_date": row_listing,
                "data_note": notes,
                "nhsa_pdf_url": "" if ind.get("_web_new") else base.get("nhsa_pdf_url", ""),
                "nhsa_ppt_url": "" if ind.get("_web_new") else base.get("nhsa_ppt_url", ""),
                "indication_short": ind_name, "indication_subtype": ind_subtype,
                "_llm_indication": pi.get("_llm_indication", False),
                "indication_full": ind_full or ind_name,
                "approval_country": country,
                "indication_approval_date": ind_approval,
                "indication_approval_source": ind_approval_source,
                "insurance_status_text": ind_ins_status, "dosage": full_dosage,
                "dosage_single": ind.get("dosage_single", ""), "frequency": ind.get("frequency", ""),
                "duration": ind.get("duration", ""), "route": ind.get("route", ""),
                "guideline_name": g_names, "guideline_recommendation": g_recs
            })
        if not processed_inds:
            # 老药线：说明书没拿到时适应症为空，但这一行本身（厂家/剂型/规格/说明书）要出，
            # 否则前端只会显示「未查到」，看起来像没跑
            rows.append({**base,
                "indication_short": "", "indication_subtype": "", "indication_full": "",
                "_llm_indication": False, "_placeholder": True,
                # 能建档出来就说明在中国有批件，获批国家就是中国
                "approval_country": "中国", "indication_approval_date": "",
                "indication_approval_source": "", "insurance_status_text": "",
                "dosage": "", "dosage_single": "", "frequency": "",
                "duration": "", "route": "",
                "guideline_name": "", "guideline_recommendation": "",
            })
    return _country_dedupe_rows(rows)

def _known_indications(name: str) -> list[dict]:
    """已入库（APPROVED）的适应症，网搜时用来判断“是否已经在库”。"""
    try:
        with SessionLocal() as s:
            rows = s.query(Drug).filter(
                or_(Drug.generic_name.contains(name), Drug.brand_name.contains(name)),
                Drug.status == "APPROVED",
            ).all()
            return [
                {"indication_short": r.indication_short or "", "indication_full": r.indication_full or ""}
                for r in rows
            ]
    except Exception as e:
        logger.warning(f"读取已入库适应症失败: {e}")
        return []


_DRUG_FORM_PREFIX_RE = re.compile(r"^(?:注射用|注射剂|冻干|重组)+")


def _drug_name_core(value: str) -> str:
    """去掉剂型前后缀和 α 后缀后的核心名；不做通用名↔商品名互转。"""
    text = re.sub(r"\s+", "", variant_normalized_name(value))
    core = _DRUG_FORM_PREFIX_RE.sub("", text)
    core = _FORM_WORD_RE.sub("", core)
    core = re.sub(r"[αβγδ]$", "", core)
    return core or text


def _library_rows_for_query(name: str) -> list[dict]:
    """在库匹配：输入通用名核心（支持前缀）或商品名；不做通用名/商品名互转。"""
    raw = re.sub(r"\s+", "", variant_normalized_name(name))
    if not raw:
        return []
    core = _drug_name_core(raw)
    input_has_form = core != raw
    try:
        with SessionLocal() as s:
            rows = s.query(Drug).filter(Drug.status == "APPROVED").all()
            matched = []
            for row in rows:
                brand = re.sub(r"\s+", "", variant_normalized_name(row.brand_name))
                generic = re.sub(r"\s+", "", variant_normalized_name(row.generic_name))
                generic_core = _drug_name_core(generic)
                brand_hit = bool(raw and brand and raw == brand)
                if input_has_form:
                    generic_hit = core == generic_core
                else:
                    generic_hit = bool(
                        generic_core
                        and len(core) >= 2
                        and (generic_core == core or generic_core.startswith(core))
                    )
                if brand_hit or generic_hit:
                    matched.append(row)
            return [_drug_to_dict(r) for r in matched]
    except Exception as e:
        logger.warning(f"读取在库药品失败 {name}: {e}")
        return []


def _cleanup_drafts(all_drafts: bool = False) -> None:
    """删掉待审核（DRAFT）行。

    all_drafts=True：全部删（后端启动时用——没点「入库」的草稿一律不留）；
    all_drafts=False：只删 24 小时前的旧草稿（查询时的兜底）。
    """
    try:
        with SessionLocal() as s:
            query = s.query(Drug).filter(Drug.status == "DRAFT")
            if not all_drafts:
                query = query.filter(Drug.updated_at < datetime.now() - timedelta(hours=24))
            removed = query.delete(synchronize_session=False)
            s.query(Drug).filter(or_(Drug.status.is_(None), Drug.status.notin_(["DRAFT", "APPROVED"]))).delete(synchronize_session=False)
            s.commit()
            if removed:
                logger.info(f"🧹 清理待审核行 {removed} 条（{'全部' if all_drafts else '超过24小时'}）")
    except Exception as e:
        logger.warning(f"清理待审核失败: {e}")


# 药名里允许：汉字/字母/数字/括号/间隔号/连字符/斜杠/百分号/希腊字母（中/长链脂肪乳、干扰素α2b、葡萄糖(5%)）
# 这里用「黑名单」只去掉真正的排版特殊符号，免得把合法药名也洗掉
_DRUG_NAME_OK_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9（）()·\-/％%\u03b1-\u03c9]+$")
_DRUG_NAME_BAD_RE = re.compile(
    r"[，。、；：！？“”‘’《》〈〉【】〔〕「」『』～~`!@#$^&*+=|\\?<>\"'\t\r\n\x00-\x1f]"
)
_EMPTY_PAREN_RE = re.compile(r"[（(]\s*[）)]")
_NAME_EDGE_RE = re.compile(r"^[\-·\s]+|[\-·\s]+$")


def _strip_unbalanced_tail(text: str) -> str:
    """去掉没配对的尾巴括号/横杠：'利妥昔单抗（' → '利妥昔单抗'。"""
    while text and text[-1] in "（(-·":
        text = text[:-1]
    if text.count("（") + text.count("(") > text.count("）") + text.count(")"):
        text = re.sub(r"[（(][^（()）]*$", "", text)
    return text.strip()


def is_valid_drug_name(name: str) -> bool:
    """药名是否不含特殊符号（空格、逗号、引号、首尾横杠…）。"""
    text = str(name or "").strip()
    if len(text) < 2:
        return False
    if not _DRUG_NAME_OK_RE.fullmatch(text):
        return False
    return not re.search(r"^[-·]|[-·]$", text)

def clean_drug_name(raw: str) -> str:
    """药品名清洗：去掉特殊符号，只留药名里会出现的东西。

    用户输入里常混进「利妥昔单抗-」「利妥昔单抗。」这种尾巴，拿去查医保局/药审中心
    一条都查不到，所以入口就要清干净。
    """
    text = _DRUG_NAME_BAD_RE.sub("", str(raw or ""))
    text = _EMPTY_PAREN_RE.sub("", text)
    text = _NAME_EDGE_RE.sub("", text)
    return _strip_unbalanced_tail(text)


def split_drug_names(raw: str) -> list[str]:
    """空格/逗号/顿号/分号/换行分隔的一大批药名，清洗后去重保序。"""
    names = [clean_drug_name(n) for n in re.split(r"[,，、;；\s]+", str(raw or ""))]
    names = [n for n in names if len(n) >= 2]
    return list(dict.fromkeys(names))[:QUERY_MAX_BATCH]


@app.get("/query/stream")
async def query_stream(request: Request, drug_names: str, current_user=Depends(require_user)):
    # 用户重新发起查询：解除上一轮等待人工完成 NMPA 安全验证的临时拦截
    nmpa_source.clear_manual_verification()
    # 每次查询前先清掉上一轮的草稿：草稿只服务当次查询，不保留
    _cleanup_drafts(all_drafts=True)
    actor = actor_snapshot(current_user)
    batch_id = uuid.uuid4().hex[:12]
    names = split_drug_names(drug_names)
    semaphore = asyncio.Semaphore(max(1, QUERY_CONCURRENCY))
    loop, queue = asyncio.get_running_loop(), asyncio.Queue()
    
    def progress_cb(drug, percent, stage): 
        asyncio.run_coroutine_threadsafe(queue.put({"type":"progress","drug":drug,"percent":percent,"stage":stage}), loop)
    
    async def process_drug(name):
        async with semaphore:
            return await _process_one(name)

    async def _process_one(name):
        try:
            existing = await loop.run_in_executor(None, _library_rows_for_query, name)
            if existing:
                # 已在库：先返回在库数据，再做增量检查（新厂家/新产品/原研新适应症）
                await queue.put({"type": "cached", "drug": name, "data": existing})
                progress_cb(name, 65, "检查 NMPA 新增厂家 / 原研新适应症")
                updates = {}
                try:
                    updates = await loop.run_in_executor(
                        None,
                        lambda: update_existing_drug(
                            name, existing, lambda p, s: progress_cb(name, p, s)
                        ),
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("在库查新失败 %s: %s", name, exc)
                    write_audit(
                        "query_update", actor=actor, request=request, drug_name=name,
                        batch_id=batch_id, resource_type="drug", status="error", message=str(exc),
                    )
                new_products = (updates or {}).get("products") or []
                new_rows = []
                if new_products:
                    upd_data = {
                        "generic_name": name,
                        "drug_type": "生物药/化学药",
                        "products": new_products,
                        "fetch_time": datetime.now().strftime("%Y-%m-%d"),
                    }
                    rows = await loop.run_in_executor(None, flatten_to_rows, upd_data)
                    for row in rows:
                        row["status"] = "DRAFT"
                    # 无草稿：查询结果只回传前端，点「入库」才写数据库
                    new_rows = _merge_spec_rows(rows)
                final_rows = existing + (new_rows or [])
                write_audit(
                    "query", actor=actor, request=request, drug_name=name, batch_id=batch_id,
                    resource_type="drug", status="ok", row_count=len(final_rows),
                    message=f"在库查询 {name}，返回 {len(final_rows)} 行（新增 {len(new_rows)} 行）",
                )
                await queue.put({
                    "type": "done", "drug": name, "data": final_rows,
                    "generics_total": 0, "generics_added": 0, "generics_truncated": False,
                    "query_name_used": "",
                })
                return

            known = await loop.run_in_executor(None, _known_indications, name)
            data = await loop.run_in_executor(
                None, lambda: fetch_new_drug(name, lambda p, s: progress_cb(name, p, s), known_indications=known)
            )
            if "error" in data:
                error_message = str(data["error"])
                write_audit(
                    "query", actor=actor, request=request, drug_name=name, batch_id=batch_id,
                    resource_type="drug", status="error", message=error_message,
                )
                if "欠费" in error_message:
                    write_audit(
                        "api_alert", actor=actor, request=request, drug_name=name, batch_id=batch_id,
                        resource_type="api", status="error", message=error_message,
                    )
                return await queue.put({"type":"biz_error","drug":name,"error":str(data["error"])})

            # 无草稿：查询结果只回传前端，点「入库」才写数据库。
            rows = await loop.run_in_executor(None, flatten_to_rows, data)
            for row in rows:
                row["status"] = "DRAFT"
            saved = _merge_spec_rows(rows)
            if not saved:
                logger.warning(f"查询 {name} 未返回任何行（官方材料/网搜均无可用数据）")
            write_audit(
                "query", actor=actor, request=request, drug_name=name, batch_id=batch_id,
                resource_type="drug", status="ok", row_count=len(saved),
                message=f"查询 {name}，返回 {len(saved)} 行",
            )
            await queue.put({
                "type": "done", "drug": name, "data": saved,
                # 仿制药提示用：境内共几家、是否被 3 家上限截断
                "generics_total": int(data.get("generics_total") or 0),
                "generics_added": int(data.get("generics_added") or 0),
                "generics_truncated": bool(data.get("generics_truncated")),
                # 原名查不到、改用编码归一后的名字查询时，前端要显示出来
                "query_name_used": str(data.get("query_name_used") or ""),
            })
        except Exception as e:
            logger.error(f"查询 {name} 严重报错: {e}", exc_info=True)
            message = str(e)
            if "视觉模型账户欠费" in message:
                message = "视觉模型账户欠费，已停止查询；请充值后再试，未使用网搜兜底"
            write_audit(
                "query", actor=actor, request=request, drug_name=name, batch_id=batch_id,
                resource_type="drug", status="error", message=message,
            )
            if "欠费" in message:
                write_audit(
                    "api_alert", actor=actor, request=request, drug_name=name, batch_id=batch_id,
                    resource_type="api", status="error", message=message,
                )
            await queue.put({"type":"biz_error","drug":name,"error":message})

    async def event_stream():
        # 按提交时间先来后到：整批拿全局队列，批内仍按 QUERY_CONCURRENCY 并发
        for n in names:
            msg = {"type": "progress", "drug": n, "percent": 0, "stage": "等待查询"}
            yield f"event: progress\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"
        async with _GLOBAL_QUERY_SEM:
            for n in names:
                msg = {"type": "progress", "drug": n, "percent": 1, "stage": "开始查询"}
                yield f"event: progress\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"
            tasks = [asyncio.create_task(process_drug(n)) for n in names]
            try:
                while tasks:
                    done, pending = await asyncio.wait(tasks, timeout=1.0)
                    tasks = list(pending)
                    while not queue.empty(): 
                        msg = await queue.get()
                        yield f"event: {msg['type']}\ndata: {json.dumps(msg, ensure_ascii=False, default=str)}\n\n"
            finally:
                for t in tasks: t.cancel()
        yield "event: close\ndata: {}\n\n"
    return StreamingResponse(event_stream(), media_type="text/event-stream")

@app.get("/manual/{acceptid}")
def get_manual(acceptid: str, request: Request, db: Session = Depends(get_db)):
    """把已收录的说明书 PDF 直接发给前端（CDE 的附件直链换会话会返回假文档，只能自己存一份）。

    acceptid 有两种：CDE 的 acceptid（纯十六进制），以及厂家官网 PDF 的 v<hash>。
    """
    if not re.fullmatch(r"v?[0-9a-f]{8,64}", acceptid or ""):
        raise HTTPException(status_code=400, detail="非法的说明书编号")
    current_user, session = resolve_session(request, db)
    if not current_user or not session:
        next_path = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(
            url=f"/login?next={quote(next_path, safe='/')}",
            status_code=302,
        )
    if current_user.must_change_password:
        return RedirectResponse(url="/change-password", status_code=302)
    for suffix in (".pdf", ".doc"):
        path = os.path.join(cde_source.MANUAL_DIR, f"{acceptid}{suffix}")
        if os.path.isfile(path):
            write_audit(
                "manual_view", actor=actor_snapshot(current_user), request=request,
                resource_type="manual", resource_id=acceptid, message=f"查看说明书 {acceptid}",
            )
            return FileResponse(path, filename=os.path.basename(path))
    raise HTTPException(status_code=404, detail="说明书未收录")

@app.get("/stats/cost")
def stats_cost(days: int = 7, _admin=Depends(require_admin)):
    """近 N 天 LLM/搜索成本汇总（P0）。"""
    return usage_store.cost_summary(days=days)


@app.get("/stats/usage")
def stats_usage(limit: int = 50, _admin=Depends(require_admin)):
    """最近调用明细，排查用。"""
    return usage_store.recent_usage(limit=limit)


@app.get("/drugs")
def list_drugs(db: Session = Depends(get_db), _user=Depends(require_user)):
    return [_drug_to_dict(r) for r in db.query(Drug).filter(Drug.status == "APPROVED").order_by(Drug.updated_at.desc()).all()]


@app.post("/drugs")
def create_drug(payload: dict, request: Request, db: Session = Depends(get_db), current_user=Depends(require_user)):
    """把前端临时行直接入库；同一身份已存在时转为 APPROVED。"""
    allowed = {c.name for c in Drug.__table__.columns} - {"id", "created_at", "updated_at"}
    data = {k: v for k, v in (payload or {}).items() if k in allowed}
    if not data.get("generic_name"):
        raise HTTPException(status_code=400, detail="缺少通用名")
    data["status"] = "APPROVED"
    row = db.query(Drug).filter(
        Drug.generic_name == data.get("generic_name", ""),
        Drug.brand_name == data.get("brand_name", ""),
        Drug.manufacturer == data.get("manufacturer", ""),
        Drug.dosage_form == data.get("dosage_form", ""),
        Drug.specification == data.get("specification", ""),
        Drug.indication_short == data.get("indication_short", ""),
        Drug.indication_subtype == data.get("indication_subtype", ""),
        Drug.indication_full == data.get("indication_full", ""),
    ).first()
    if not row:
        # 不分规格建档：同产品同适应症只是规格不同，合并到同一行，规格用；拼接
        row = db.query(Drug).filter(
            Drug.generic_name == data.get("generic_name", ""),
            Drug.brand_name == data.get("brand_name", ""),
            Drug.manufacturer == data.get("manufacturer", ""),
            Drug.dosage_form == data.get("dosage_form", ""),
            Drug.indication_short == data.get("indication_short", ""),
            Drug.indication_subtype == data.get("indication_subtype", ""),
            Drug.indication_full == data.get("indication_full", ""),
        ).first()
        if row:
            parts = []
            for spec in re.split(
                r"[；;，,]+",
                f"{row.specification or ''}；{data.get('specification') or ''}",
            ):
                spec = spec.strip()
                if spec and spec not in parts:
                    parts.append(spec)
            if parts:
                data["specification"] = "；".join(parts)
    before = _drug_to_dict(row) if row else None
    if row:
        for key, value in data.items():
            setattr(row, key, value)
    else:
        row = Drug(**data)
        db.add(row)
    row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    write_audit(
        "drug_update" if before else "drug_create",
        actor=actor_snapshot(current_user), request=request,
        resource_type="drug", resource_id=str(row.id), drug_name=row.generic_name,
        row_count=1, before=before, after=_drug_to_dict(row),
        message=f"{'更新' if before else '新增'}药品 {row.generic_name}（入库）",
    )
    write_audit(
        "approve", actor=actor_snapshot(current_user), request=request,
        resource_type="drug", resource_id=str(row.id), drug_name=row.generic_name,
        row_count=1, message=f"入库 {row.generic_name}",
    )
    return _drug_to_dict(row)


@app.post("/drugs/approve-rows")
def approve_rows(payload: dict, request: Request, db: Session = Depends(get_db),
                 current_user=Depends(require_user)):
    """无草稿模式：前端把当前表格里的行整批提交，直接写入 APPROVED。"""
    rows = (payload or {}).get("rows") or []
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=400, detail="缺少 rows")
    approved = []
    errors = []
    for row in rows[:500]:
        if not isinstance(row, dict) or not str(row.get("generic_name") or "").strip():
            errors.append({"generic_name": "", "error": "缺少通用名"})
            continue
        try:
            approved.append(create_drug(row, request, db, current_user))
        except HTTPException as exc:
            errors.append({"generic_name": str(row.get("generic_name") or ""), "error": str(exc.detail)})
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            errors.append({"generic_name": str(row.get("generic_name") or ""), "error": str(exc)})
    return {"approved": len(approved), "data": approved, "errors": errors}


@app.post("/drugs/draft")
def create_draft(payload: dict, request: Request, db: Session = Depends(get_db), current_user=Depends(require_user)):
    allowed = {c.name for c in Drug.__table__.columns} - {"id", "created_at", "updated_at"}
    data = {k: v for k, v in (payload or {}).items() if k in allowed}
    if not data.get("generic_name"):
        raise HTTPException(status_code=400, detail="缺少通用名")
    data["status"] = "DRAFT"
    row = db.query(Drug).filter(
        Drug.generic_name == data.get("generic_name", ""),
        Drug.brand_name == data.get("brand_name", ""),
        Drug.manufacturer == data.get("manufacturer", ""),
        Drug.dosage_form == data.get("dosage_form", ""),
        Drug.specification == data.get("specification", ""),
        Drug.indication_short == data.get("indication_short", ""),
        Drug.indication_subtype == data.get("indication_subtype", ""),
        Drug.indication_full == data.get("indication_full", ""),
    ).first()
    if row:
        if row.status == "APPROVED":
            return _drug_to_dict(row)
        for key, value in data.items():
            setattr(row, key, value)
    else:
        row = Drug(**data)
        db.add(row)
    row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    write_audit(
        "draft_create", actor=actor_snapshot(current_user), request=request,
        resource_type="drug", resource_id=str(row.id), drug_name=row.generic_name,
        row_count=1, after=_drug_to_dict(row), message=f"新增草稿 {row.generic_name}",
    )
    return _drug_to_dict(row)


@app.patch("/drugs/{drug_id}/draft")
def update_draft(drug_id: int, payload: dict, request: Request, db: Session = Depends(get_db),
                 current_user=Depends(require_user)):
    row = db.query(Drug).filter(Drug.id == drug_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="药品不存在")
    if row.status == "APPROVED":
        return _drug_to_dict(row)
    before = _drug_to_dict(row)
    allowed = {c.name for c in Drug.__table__.columns} - {"id", "created_at", "updated_at"} - LOCKED_EDIT_FIELDS
    for key, value in (payload or {}).items():
        if key in allowed:
            setattr(row, key, value)
    row.status = "DRAFT"
    row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    write_audit(
        "draft_update", actor=actor_snapshot(current_user), request=request,
        resource_type="drug", resource_id=str(row.id), drug_name=row.generic_name,
        row_count=1, before=before, after=_drug_to_dict(row), message=f"修改草稿 {row.generic_name}",
    )
    return _drug_to_dict(row)


@app.post("/drugs/{drug_id}/approve")
def approve_drug(drug_id: int, request: Request, db: Session = Depends(get_db),
                 current_user=Depends(require_user)):
    row = db.query(Drug).filter(Drug.id == drug_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="药品不存在")
    row.status = "APPROVED"
    row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    write_audit(
        "approve", actor=actor_snapshot(current_user), request=request,
        resource_type="drug", resource_id=str(row.id), drug_name=row.generic_name,
        row_count=1, message=f"入库 {row.generic_name}",
    )
    return _drug_to_dict(row)


@app.post("/drugs/approve-all")
def approve_all(payload: dict, request: Request, db: Session = Depends(get_db),
                current_user=Depends(require_user)):
    """一键入库：把前端当前表格里的待审核数据批量改为 APPROVED。"""
    raw_ids = (payload or {}).get("ids") or []
    ids = [int(i) for i in raw_ids if str(i).isdigit()][:500]
    if not ids:
        raise HTTPException(status_code=400, detail="缺少 ids")
    rows = db.query(Drug).filter(Drug.id.in_(ids), Drug.status == "DRAFT").all()
    now = datetime.now()
    for row in rows:
        row.status = "APPROVED"
        row.updated_at = now
    db.commit()
    write_audit(
        "approve_all", actor=actor_snapshot(current_user), request=request,
        resource_type="drug", row_count=len(rows), extra={"ids": [r.id for r in rows]},
        message=f"批量入库 {len(rows)} 条",
    )
    return {"approved": len(rows), "ids": [r.id for r in rows]}


@app.post("/drugs/delete-rows")
def delete_rows(payload: dict, request: Request, db: Session = Depends(get_db),
                current_user=Depends(require_user)):
    """批量删除：按 id 删除选中的已持久化行；已入库行仅管理员可删。"""
    raw_ids = (payload or {}).get("ids") or []
    ids = [int(i) for i in raw_ids if str(i).isdigit()]
    ids = list(dict.fromkeys(ids))[:500]
    if not ids:
        raise HTTPException(status_code=400, detail="缺少 ids")
    rows = db.query(Drug).filter(Drug.id.in_(ids)).all()
    if any(row.status == "APPROVED" for row in rows) and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="普通用户不能删除已入库数据")
    deleted_ids = [row.id for row in rows]
    for row in rows:
        db.delete(row)
    db.commit()
    write_audit(
        "drug_bulk_delete", actor=actor_snapshot(current_user), request=request,
        resource_type="drug", row_count=len(rows), extra={"ids": deleted_ids},
        message=f"批量删除 {len(rows)} 条",
    )
    return {"deleted": len(rows), "ids": deleted_ids}


@app.patch("/drugs/{drug_id}")
def update_drug(drug_id: int, payload: dict, request: Request, db: Session = Depends(get_db),
                current_user=Depends(require_user)):
    row = db.query(Drug).filter(Drug.id == drug_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="药品不存在")
    was_approved = row.status == "APPROVED"
    before = _drug_to_dict(row)
    locked = set() if current_user.role == "admin" else LOCKED_EDIT_FIELDS
    allowed = {c.name for c in Drug.__table__.columns} - {"id", "created_at", "updated_at"} - locked
    for key, value in (payload or {}).items():
        if key in allowed:
            setattr(row, key, value)
    row.status = "APPROVED"
    if not was_approved:
        row.updated_at = datetime.now()
    db.commit()
    db.refresh(row)
    write_audit(
        "drug_update", actor=actor_snapshot(current_user), request=request,
        resource_type="drug", resource_id=str(row.id), drug_name=row.generic_name,
        row_count=1, before=before, after=_drug_to_dict(row),
        message=f"修改药品 {row.generic_name}",
    )
    return _drug_to_dict(row)


@app.delete("/drugs/{drug_id}")
def delete_drug(drug_id: int, request: Request, db: Session = Depends(get_db),
                current_user=Depends(require_user)):
    row = db.query(Drug).filter(Drug.id == drug_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="药品不存在")
    if row.status == "APPROVED" and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="普通用户不能删除已入库数据")
    before = _drug_to_dict(row)
    drug_name = row.generic_name
    db.delete(row)
    db.commit()
    write_audit(
        "drug_delete", actor=actor_snapshot(current_user), request=request,
        resource_type="drug", resource_id=str(drug_id), drug_name=drug_name,
        row_count=1, before=before,
        message=f"删除药品 {drug_name}（状态 {before.get('status', '')}）",
    )
    return {"deleted": drug_id}

def _drug_to_dict(d: Drug) -> dict: 
    result = {}
    for c in d.__table__.columns:
        if c.name == "created_at": continue
        val = getattr(d, c.name)
        if isinstance(val, str):
            val = re.sub(r'[\x00-\x1F\x7F]', '', val).strip()
        if c.name == "updated_at" and val:
            val = val.strftime("%Y-%m-%d %H:%M:%S")
        result[c.name] = val
    return result
