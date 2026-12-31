"""通用适应症获批日期解析：只在“证据句”里取日期，不猜、不按病名批量赋值。

规则（不依赖病名词典）：
1. 日期必须和病名出现在同一句；
2. 一线/二线/围术期/HER2/单药/鳞/非鳞等限定词必须一致；
3. “首次上市/首次获批”句里与药品上市同月的日期不算适应症获批；
4. 同一月份至少 2 个独立域名来源一致才采用，否则返回空。
"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlparse

from disease_terms import ALIASES_DICT, DISEASE_ALIASES

DATE_RE = re.compile(r"(20\d{2})\s*[年\-/.]\s*(\d{1,2})(?:\s*[月\-/.]\s*(\d{1,2}))?")
MONTH_DAY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*日")
SENTENCE_RE = re.compile(r"[。；;\n]")
LAUNCH_HINT = re.compile(r"首次上市|首次获批|首个适应症|第一项适应症")
LINE_WORDS = ("一线", "二线", "三线")
AGE_MARKERS = ("成人", "青少年", "儿童", "婴幼儿", "婴儿", "老年")
_OFFICIAL_DOMAINS: set[str] | None = None


def _ym(value):
    m = re.match(r"(\d{4})\D+(\d{1,2})", str(value or ""))
    if not m:
        return None
    return int(m.group(1)), int(m.group(2))


def _features(full: str) -> dict:
    text = str(full or "")
    feats = {"line": "", "adjuvant": False, "her2": False, "mono": False, "subtype": "", "age": ""}
    for word in LINE_WORDS:
        if word in text:
            feats["line"] = word
            break
    feats["adjuvant"] = bool(re.search(r"新辅助|围术期|辅助治疗", text))
    feats["her2"] = "维迪西妥" in text or "HER2" in text.upper()
    feats["mono"] = "单药" in text
    if "非鳞" in text:
        feats["subtype"] = "非鳞"
    elif "鳞状" in text or "鳞癌" in text:
        feats["subtype"] = "鳞"
    for word in AGE_MARKERS:
        if word in text:
            feats["age"] = word
            break
    return feats


def _feature_ok(sentence: str, feats: dict) -> bool:
    if feats["line"] and feats["line"] not in sentence:
        return False
    if feats["adjuvant"] and not re.search(r"新辅助|围术期|辅助", sentence):
        return False
    if feats["her2"] and not ("维迪西妥" in sentence or "HER2" in sentence.upper()):
        return False
    if feats["mono"] and "单药" not in sentence:
        return False
    if feats["subtype"] == "非鳞" and "非鳞" not in sentence:
        return False
    if feats["subtype"] == "鳞" and "非鳞" in sentence:
        return False
    # 新闻常省略人群词（如只写“用于治疗结节性瘙痒”），不强求出现；
    # 但句中出现其他人群词时必须与适应症人群一致，避免成人/青少年串行。
    if feats["age"] and any(w in sentence for w in AGE_MARKERS) and feats["age"] not in sentence:
        return False
    return True


def _valid_date(year: int, month: int, day: int, china_month) -> bool:
    now = datetime.now()
    if not (1990 <= year <= now.year and 1 <= month <= 12):
        return False
    if day and not 1 <= day <= 31:
        return False
    if (year, month) > (now.year, now.month):
        return False
    if china_month and (year, month) < china_month:
        return False
    return True


def _disease_matches(sentence: str, disease: str) -> bool:
    disease = str(disease or "").strip()
    if not disease:
        return False
    candidates = [disease]
    core_disease = disease
    for word in (*AGE_MARKERS, "中重度", "重度", "轻度", "局部晚期", "晚期",
                 "转移性", "复发", "不可切除", "可手术", "新辅助", "术后", "术前"):
        core_disease = core_disease.replace(word, "")
    core_disease = core_disease.strip()
    if core_disease and core_disease != disease:
        candidates.extend([core_disease, *DISEASE_ALIASES.get(core_disease, ())])
    candidates.extend(DISEASE_ALIASES.get(disease, ()))
    for term in list(candidates):
        standard = ALIASES_DICT.get(str(term or "").lower())
        if standard:
            candidates.append(standard)
            candidates.extend(DISEASE_ALIASES.get(standard, ()))
    ages = [word for word in AGE_MARKERS if word in disease]
    sentence_ages = [word for word in AGE_MARKERS if word in sentence]
    if ages and sentence_ages and not all(word in sentence for word in ages):
        return False
    for candidate in candidates:
        candidate = str(candidate or "").strip()
        if not candidate:
            continue
        if candidate in sentence:
            return True
        remainder = candidate
        for word in (*AGE_MARKERS, "中重度", "重度", "轻度", "局部晚期", "晚期",
                     "转移性", "复发", "不可切除", "可手术", "新辅助", "术后", "术前"):
            remainder = remainder.replace(word, "")
        if len(remainder) >= 2 and remainder in sentence:
            return True
    return False


def dates_in_text(
    text: str, disease: str, full: str, china_date: str = "", year_hint: int | None = None
) -> list[tuple[str, str]]:
    """返回 (YYYY-MM-DD 或 YYYY-MM, 证据句) 列表。"""
    out = []
    china = _ym(china_date)
    feats = _features(full)
    for sentence in SENTENCE_RE.split(str(text or "")):
        sentence = sentence.strip()
        if not sentence or not _disease_matches(sentence, disease) or not _feature_ok(sentence, feats):
            continue
        if not re.search(r"批准|获批|上市|NMPA|FDA", sentence):
            continue
        launch_sentence = bool(LAUNCH_HINT.search(sentence))
        matched_spans: list[tuple[int, int]] = []
        for m in DATE_RE.finditer(sentence):
            year, month = int(m.group(1)), int(m.group(2))
            day = int(m.group(3)) if m.group(3) else 0
            if not _valid_date(year, month, day, china):
                continue
            if launch_sentence and china and (year, month) == china:
                continue
            matched_spans.append(m.span())
            out.append((f"{year:04d}-{month:02d}" + (f"-{day:02d}" if day else ""), sentence[:180]))
        # 新闻标题常只写「12月25日」不带年份；没有完整年份的日期用命中发布日期或当前/上一年推断
        now = datetime.now()
        for m in MONTH_DAY_RE.finditer(sentence):
            if any(start <= m.start() < end for start, end in matched_spans):
                continue
            month, day = int(m.group(1)), int(m.group(2))
            year = year_hint or (now.year if (month, day) <= (now.month, now.day) else now.year - 1)
            if not _valid_date(year, month, day, china):
                continue
            if launch_sentence and china and (year, month) == china:
                continue
            out.append((f"{year:04d}-{month:02d}-{day:02d}", sentence[:180]))
    return out


def _domain(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except Exception:
        return ""


def _official_domains() -> set[str]:
    global _OFFICIAL_DOMAINS
    if _OFFICIAL_DOMAINS is not None:
        return _OFFICIAL_DOMAINS
    domains = {"nmpa.gov.cn", "cde.org.cn", "nhsa.gov.cn", "gov.cn"}
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "official_news_sources.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            config = json.load(f)
        for item in (config or {}).values():
            if not isinstance(item, dict):
                continue
            if item.get("enabled") is False:
                continue
            domain = str(item.get("domain") or "").strip().lower().lstrip(".")
            if domain:
                domains.add(domain)
    except Exception:  # noqa: BLE001
        pass
    _OFFICIAL_DOMAINS = domains
    return domains


def _is_official_url(url: str) -> bool:
    domain = _domain(url)
    return bool(domain) and any(domain == d or domain.endswith("." + d) for d in _official_domains())


def resolve_from_hits(hits: list[dict], disease: str, full: str, china_date: str = "") -> dict | None:
    """从搜索结果里找日期：官方来源单条即可；普通来源仍需同月至少 2 个独立域名。"""
    buckets = defaultdict(
        lambda: {"domains": set(), "url": "", "evidence": "", "date": "", "official": False}
    )

    for hit in hits or []:
        texts: list[str] = []
        for key in ("title", "content", "summary", "snippet"):
            value = str(hit.get(key) or "").strip()
            if value and value not in texts:
                texts.append(value)
        text = " ".join(texts)
        url = str(hit.get("url") or "")
        domain = _domain(url)
        official = _is_official_url(url)
        hit_year = None
        date_meta = str(hit.get("date") or "")
        m_year = re.search(r"(20\d{2})", date_meta)
        if m_year:
            hit_year = int(m_year.group(1))
        for date, evidence in dates_in_text(text, disease, full, china_date, hit_year):
            bucket = buckets[date[:7]]
            bucket["domains"].add(domain)
            bucket["official"] = bucket["official"] or official
            if len(date) > len(bucket["date"]):
                bucket["date"] = date
            if not bucket["url"]:
                bucket["url"], bucket["evidence"] = url, evidence
    official_buckets = [(month, bucket) for month, bucket in buckets.items() if bucket["official"]]
    if official_buckets:
        # 同一适应症可能有多篇官方材料（新闻稿、投资者 PDF 等）；来源都可靠时取最早的，
        # 避免把后续会议/财报 PDF 的日期当成获批日
        best_month, best = min(official_buckets, key=lambda kv: (-len(kv[1]["domains"]), kv[0]))
        return {"date": best.get("date") or best_month, "source": best["url"], "evidence": best["evidence"]}
    ranked = sorted(
        ((month, b) for month, b in buckets.items() if len(b["domains"]) >= 2),
        key=lambda kv: -len(kv[1]["domains"]),
    )
    if not ranked:
        return None
    best_month, best = ranked[0]
    if len(ranked) > 1 and len(ranked[1][1]["domains"]) == len(best["domains"]):
        return None  # 两个月份打平，无法判断
    return {"date": best.get("date") or best_month, "source": best["url"], "evidence": best["evidence"]}


def resolve_indication_approval_date(
    search_fn, generic: str, full: str, short: str, china_date: str = "", max_results: int = 6
) -> dict | None:
    """通用入口：网搜 + 证据句 + 双来源校验。"""
    disease = re.sub(r"[（(].*?[）)]", "", str(short or "")).strip()
    if len(disease) < 2 or not str(full or "").strip():
        return None
    query = f"{generic} {disease} 获批 时间 NMPA"
    hits = search_fn(query, max_results)
    return resolve_from_hits(hits, disease, full, china_date)
