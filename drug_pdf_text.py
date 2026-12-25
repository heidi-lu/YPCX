# -*- coding: utf-8 -*-
"""NHSA 药品申报 PDF 的按需解析与文本缓存。

- 优先读 source_snapshot 里缓存的原始 PDF，没有快照时按 URL 下载一次；
- 按页保存文本，并抽取「所治疗疾病基本情况」栏目；
- 同一个 URL 只解析一次，后续疾病检索直接命中缓存；
- 疾病检索：先找已缓存 PDF，没有再按药品名查 NHSA（新药优先），找到第一份有效且相关 PDF 即停。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import unicodedata
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import fitz
import requests

import source_snapshot

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
CACHE_DIR = BASE_DIR / "data" / "pdf_text_cache"
LOCK = threading.RLock()
PDF_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
    "Accept": "application/pdf,*/*;q=0.8",
}

HEADING_RE = re.compile(r"所\s*治\s*疗\s*疾\s*病\s*基\s*本\s*情\s*况")
FALLBACK_HEADING_RE = re.compile(r"疾\s*病\s*基\s*本\s*情\s*况")
BOUNDARY_TERMS = (
    "中国大陆首次上市时间",
    "同疾病治疗领域内或同药理作用",
    "同疾病治疗领域",
    "同药理作用",
    "现行医保目录的医保支付范围",
    "药品上市情况",
    "是否已获批上市",
    "注册证号/批准文号",
    "该通用名全球首个上市",
    "该通用名全球首次上市",
    "是否为OTC",
    "企业承诺书",
    "说明书用法用量",
    "说明书全部适应症",
    "药品修改前法定说明书",
    "药品修改后法定说明书",
)
BOUNDARY_RE = re.compile("|".join(re.escape(term) for term in BOUNDARY_TERMS))
URL_YEAR_RE = re.compile(r"(?:Ypsn|Ypsw|YPSN|YPSW)\s*(\d{4})")
SECTION_TITLE = "所治疗疾病基本情况"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _cache_path(url: str) -> Path:
    digest = hashlib.sha1(str(url).encode("utf-8")).hexdigest()
    return CACHE_DIR / f"{digest}.json"


def file_name_from_url(url: str) -> str:
    path = urlparse(str(url or "")).path
    return unquote(Path(path).name) or str(url or "")


def url_year(url: str) -> int:
    match = URL_YEAR_RE.search(str(url or ""))
    return int(match.group(1)) if match else 0


def _clean_section(text: str) -> str:
    text = str(text or "").replace("\r", "\n").replace("\u00a0", " ")
    text = re.sub(r"[ \t\u3000]+", " ", text)
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if lines and line == lines[-1]:
            continue
        lines.append(line)
    return "\n".join(lines).strip()


def extract_disease_background(full_text: str) -> dict | None:
    """从 PDF 全文截取「所治疗疾病基本情况」栏目；找不到返回 None。"""
    if not full_text:
        return None
    match = HEADING_RE.search(full_text) or FALLBACK_HEADING_RE.search(full_text)
    if not match:
        return None
    tail = full_text[match.end():]
    boundary = BOUNDARY_RE.search(tail)
    # 表单下一段的编号选项（如“1.2026年12月31日协议到期…”）不是疾病正文。
    numbered = re.search(r"\n\s*\d{1,2}\s*[.、]\s*\S", tail)
    ends = []
    if boundary:
        ends.append(boundary.start())
    if numbered:
        ends.append(numbered.start())
    end = match.end() + min(ends) if ends else min(len(full_text), match.end() + 8000)
    section = _clean_section(full_text[match.end():end])
    if len(re.sub(r"\s+", "", section)) < 10:
        return None
    return {"section_title": SECTION_TITLE, "section_text": section}


def parse_pdf_bytes(data: bytes, *, url: str = "", drug_name: str = "") -> dict:
    """解析 PDF 字节，返回可写入缓存的记录（不写文件）。"""
    digest = hashlib.sha256(data).hexdigest()
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        return {
            "url": url, "file_name": file_name_from_url(url), "drug_name": drug_name,
            "sha256": digest, "page_count": 0, "pages": [], "status": "failed",
            "error": f"PDF打开失败：{type(exc).__name__}: {str(exc)[:120]}",
            "section_title": "", "section_text": "", "section_page": 0, "parsed_at": _now(),
        }
    try:
        pages = [doc.load_page(index).get_text("text") or "" for index in range(doc.page_count)]
    finally:
        doc.close()
    full_text = "\n".join(pages)
    section = extract_disease_background(full_text)
    section_page = 0
    if section:
        for index, page_text in enumerate(pages, start=1):
            if HEADING_RE.search(page_text) or FALLBACK_HEADING_RE.search(page_text):
                section_page = index
                break
        if not section_page:
            # 标题跨页时，退回到包含“疾病基本情况”字样的页
            for index, page_text in enumerate(pages, start=1):
                if "疾病基本情况" in page_text:
                    section_page = index
                    break
    return {
        "url": url,
        "file_name": file_name_from_url(url),
        "drug_name": drug_name,
        "sha256": digest,
        "page_count": len(pages),
        "pages": pages,
        "status": "ok" if section else "no_section",
        "error": "" if section else "未找到「所治疗疾病基本情况」栏目",
        "section_title": section["section_title"] if section else "",
        "section_text": section["section_text"] if section else "",
        "section_page": section_page,
        "parsed_at": _now(),
    }


def _download_pdf(url: str, timeout: int = 30) -> bytes | None:
    try:
        response = requests.get(url, headers=PDF_HEADERS, timeout=timeout)
        response.raise_for_status()
        if response.content[:4] == b"%PDF":
            return response.content
        return None
    except Exception as exc:  # noqa: BLE001
        logger.info("药品PDF下载失败 %s: %s", url, exc)
        return None


def load_cached_record(url: str) -> dict | None:
    path = _cache_path(url)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取药品PDF文本缓存失败 %s: %s", path, exc)
        return None


def save_cached_record(record: dict) -> None:
    url = str(record.get("url") or "")
    if not url:
        return
    try:
        with LOCK:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            path = _cache_path(url)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
    except Exception as exc:  # noqa: BLE001
        logger.warning("保存药品PDF文本缓存失败 %s: %s", url, exc)


def get_pdf_text_record(url: str, *, drug_name: str = "", force: bool = False) -> dict | None:
    """查缓存；没有则从快照/下载解析一次并写入缓存。"""
    url = str(url or "").strip()
    if not url:
        return None
    with LOCK:
        existing = None if force else load_cached_record(url)
        if existing is not None:
            if drug_name and not existing.get("drug_name"):
                existing["drug_name"] = drug_name
                save_cached_record(existing)
            return existing
    data = source_snapshot.load_doc(url)
    if not data:
        data = _download_pdf(url)
    if not data:
        record = {
            "url": url, "file_name": file_name_from_url(url), "drug_name": drug_name,
            "sha256": "", "page_count": 0, "pages": [], "status": "failed",
            "error": "无缓存快照且下载失败", "section_title": "", "section_text": "",
            "section_page": 0, "parsed_at": _now(),
        }
    else:
        record = parse_pdf_bytes(data, url=url, drug_name=drug_name)
    with LOCK:
        cached = load_cached_record(url)
        if cached is not None and cached.get("status") == "ok":
            return cached
        save_cached_record(record)
    return record


def iter_cached_records() -> list[dict]:
    if not CACHE_DIR.exists():
        return []
    records: list[dict] = []
    for path in sorted(CACHE_DIR.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if isinstance(record, dict) and record.get("status") in {"ok", "no_section"}:
            records.append(record)
    return records


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    return re.sub(r"\s+", "", text)


def _disease_terms(name: str) -> list[str]:
    raw = str(name or "").strip()
    if not raw:
        return []
    terms: list[str] = [raw]
    try:
        from disease_terms import ALIASES_DICT, DISEASE_ALIASES
        canonical = ALIASES_DICT.get(raw.lower()) or ALIASES_DICT.get(raw)
        for item in [canonical] + list(DISEASE_ALIASES.get(canonical or "", [])):
            if item and item not in terms:
                terms.append(str(item))
    except Exception:  # noqa: BLE001
        pass
    return terms


def _doc_matches(record: dict, terms: list[str]) -> bool:
    haystack = _normalize(str(record.get("section_text") or ""))
    if not haystack:
        return False
    for term in terms:
        normalized = _normalize(term)
        if len(normalized) < 2:
            continue
        position = haystack.find(normalized)
        if position == -1:
            continue
        # 只顺带提一次（如“剔除合并哮喘”）不算该 PDF 的主病种；
        # 必须在导语靠前位置出现，或出现至少两次。
        if haystack.count(normalized) >= 2 or position <= 120:
            return True
    return False


def _record_full_text(record: dict) -> str:
    pages = record.get("pages")
    if isinstance(pages, list) and pages:
        return "\n".join(str(page or "") for page in pages)
    return str(record.get("section_text") or "")


def _term_hits(text: str, terms: list[str]) -> int:
    normalized = _normalize(text)
    hits = 0
    for term in terms:
        key = _normalize(term)
        if len(key) >= 2:
            hits = max(hits, normalized.count(key))
    return hits


def _chars_pattern(label: str) -> str:
    """跨换行/空格匹配中文栏目标题，不改变取回的原文。"""
    chunks = []
    for char in label:
        if char.isspace():
            continue
        if char in "“”\"'‘’":
            chunks.append(r"[\s“”\"'‘’]*")
        else:
            chunks.append(re.escape(char) + r"\s*")
    return "".join(chunks)


def _legacy_disease_passage(raw: str, terms: list[str]) -> str:
    """旧版申报表无「疾病基本情况」栏时，只取疾病负担原文栏目。

    不返回封面、申报时间、规格、价格、政策论证等整份表格。优先取
    「所治疗疾病对公共健康的影响描述」；若该栏目不是讨论查询疾病则返回空。
    """
    headings = (
        "所治疗疾病对公共健康的影响描述",
        "疾病对公共健康的影响描述",
        "对公共健康的影响描述",
    )
    boundaries = (
        "符合“保基本”原则描述", "弥补目录短板描述", "临床管理难度描述",
        "创新程度", "应用创新", "传承性（仅中成药填写）",
        "五、创新性信息", "六、公平性信息",
    )
    for heading in headings:
        match = re.search(_chars_pattern(heading), raw)
        if not match:
            continue
        tail = raw[match.end():]
        end = len(tail)
        for label in boundaries:
            boundary = re.search(_chars_pattern(label), tail)
            if boundary and boundary.start() < end:
                end = boundary.start()
        passage = tail[:end].strip()
        if passage and _term_hits(passage, terms) > 0:
            return passage
    return ""


def _terms_with_parenthetical_abbreviations(raw: str, terms: list[str]) -> list[str]:
    """补充原文里紧跟病名括号的英文缩写，如 哮喘（SEA）→ SEA。"""
    expanded = list(terms)
    seen = {_normalize(term) for term in expanded}
    for term in terms:
        if len(_normalize(term)) < 2:
            continue
        for match in re.finditer(re.escape(term), raw, flags=re.IGNORECASE):
            tail = raw[match.end():match.end() + 24]
            abbr = re.match(r"\s*[（(]\s*([A-Za-z][A-Za-z0-9-]{1,9})\s*[）)]", tail)
            if not abbr:
                continue
            key = _normalize(abbr.group(1))
            if key and key not in seen:
                seen.add(key)
                expanded.append(abbr.group(1))
    return expanded


def _record_evidence(record: dict, terms: list[str]) -> dict | None:
    """为当前疾病取原文证据。

    新版申报表只取“所治疗疾病基本情况”整段原文，并识别原文里紧跟病名
    括号的英文缩写；栏目写的是其他病时不把整份申报表塞进字段。
    旧模板没有这个栏目时，只取「对公共健康的影响描述」原始段落，
    不返回整份申报表（封面、申报时间、规格、价格、政策说明都不属于疾病信息）。
    """
    section = str(record.get("section_text") or "").strip()
    raw = _record_full_text(record).strip()
    if not raw:
        return None
    if section:
        section_terms = _terms_with_parenthetical_abbreviations(raw, terms)
        if _doc_matches({"section_text": section}, section_terms):
            return {
                "text": section, "priority": 2,
                "hits": max(1, _term_hits(section, section_terms)), "kind": "section",
            }
        # 有标准栏目但不是当前疾病：这页是其他适应症的资料，不用全文充当证据。
        return None
    passage = _legacy_disease_passage(raw, terms)
    if not passage:
        return None
    return {"text": passage, "priority": 1, "hits": _term_hits(passage, terms), "kind": "legacy_passage"}


def _record_to_source(record: dict, evidence: dict | None = None) -> dict:
    url = str(record.get("url") or "")
    name = str(record.get("drug_name") or "").strip()
    file_name = str(record.get("file_name") or file_name_from_url(url))
    title = f"药品申报PDF：{name}（{file_name}）" if name else f"药品申报PDF：{file_name}"
    text = str((evidence or {}).get("text") or record.get("section_text") or "").strip()
    return {
        "kind": "drug_pdf",
        "title": title,
        "url": url,
        "site_name": "nhsa.gov.cn / 药品申报资料",
        "date": str(url_year(url) or ""),
        "file_name": file_name,
        "drug_name": name,
        "section_page": record.get("section_page") or 0,
        "text": text,
        # 整段原文可能超过给模型阅读的预算；专属字段直接取原文，不受预算截断。
        "field_text": text,
    }


def _candidate_drugs(terms: list[str]) -> list[dict]:
    """从本地药品表按适应症匹配候选药，按 NHSA 链接年份/上市时间新到旧排序。"""
    try:
        from db import SessionLocal
        from models import Drug
    except Exception as exc:  # noqa: BLE001
        logger.warning("加载药品表失败: %s", exc)
        return []
    normalized_terms = [_normalize(t) for t in terms if len(_normalize(t)) >= 2]
    if not normalized_terms:
        return []
    candidates: dict[str, dict] = {}
    try:
        with SessionLocal() as session:
            rows = session.query(Drug).filter(Drug.is_deleted == False).all()  # noqa: E712
            for row in rows:
                blob = _normalize(" ".join([
                    str(row.indication_short or ""), str(row.indication_subtype or ""),
                    str(row.indication_full or ""),
                ]))
                if not any(term in blob for term in normalized_terms):
                    continue
                generic = str(row.generic_name or "").strip()
                if not generic:
                    continue
                candidate = candidates.setdefault(generic, {"generic_name": generic, "urls": [], "year": 0, "approval_date": ""})
                url = str(row.nhsa_pdf_url or "").strip()
                if url and url not in candidate["urls"]:
                    candidate["urls"].append(url)
                year = url_year(url)
                if year > candidate["year"]:
                    candidate["year"] = year
                m = re.search(r"(19|20)\d{2}", str(row.china_approval_date or ""))
                if m and not candidate["approval_date"]:
                    candidate["approval_date"] = m.group(0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取药品表候选失败: %s", exc)
        return []
    ordered = sorted(candidates.values(), key=lambda item: (-(item["year"] or 0), str(item["approval_date"]), str(item["generic_name"])))
    # 本地药品表可能还没收录较新的药：再用已下载的医保目录字典补候选名。
    # 字典只提供药名，真正是否采用仍由 NHSA 申报原文是否提到该病决定。
    try:
        dictionary = json.loads((BASE_DIR / "nhi_dictionary.json").read_text(encoding="utf-8"))
        known = {_normalize(item["generic_name"]) for item in ordered}
        for value in dictionary.values():
            if not isinstance(value, dict):
                continue
            generic = str(value.get("generic_name") or "").strip()
            if not generic or _normalize(generic) in known:
                continue
            blob = _normalize(" ".join([
                str(value.get("latest_restriction") or ""),
                str(value.get("insurance_restriction") or ""),
            ]))
            if not any(term in blob for term in normalized_terms):
                continue
            called_year = max((int(y) for y in (value.get("catalog_years") or {}).values() if str(y).isdigit()), default=0)
            known.add(_normalize(generic))
            ordered.append({"generic_name": generic, "urls": [], "year": called_year, "approval_date": ""})
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取医保目录字典候选失败: %s", exc)
    return ordered


def _find_pdf_for_drug_via_nhsa(generic_name: str, terms: list[str], seen_urls: set[str]) -> dict | None:
    """按药名查 NHSA 文件列表（新药优先），返回第一个有效且与当前疾病相关的 PDF 来源。"""
    try:
        import nhsa_crawler
        files = nhsa_crawler.find_drug_files(generic_name) or []
    except Exception as exc:  # noqa: BLE001
        logger.info("NHSA按药名查PDF失败 %s: %s", generic_name, exc)
        return None
    files = sorted(files, key=lambda item: -(int(item.get("year") or 0)))
    for item in files:
        if str(item.get("type") or "").lower() != "pdf":
            continue
        url = str(item.get("url") or "").strip()
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        record = get_pdf_text_record(url, drug_name=generic_name)
        evidence = _record_evidence(record or {}, terms)
        if evidence:
            return _record_to_source(record, evidence)
    return None


def find_drug_pdf_sources_for_disease(name: str, limit: int = 3) -> tuple[list[dict], list[str]]:
    """返回最多 limit 个不同药品的申报 PDF 来源。

    先由本地已入库药品的适应症（以及医保目录限制）确定“确实治疗该病”的候选药；
    再从候选药的已缓存 PDF 里按证据强弱选择，不足 limit 个时按药名去 NHSA 补查。
    不能只因为某药材料里顺带提到该病（例如卒中材料提到合并糖尿病）就把它选进来。
    """
    terms = _disease_terms(name)
    if not terms:
        return [], []
    limit = max(1, min(int(limit), 3))
    candidates = _candidate_drugs(terms)
    allowed_names = {_normalize(str(item.get("generic_name") or "")) for item in candidates}
    all_cached = iter_cached_records()
    selected: list[dict] = []
    selected_names: set[str] = set()
    seen_urls: set[str] = set(str(r.get("url") or "") for r in all_cached)

    # 每个药只留一份最有力的原文：先看是否命中专属栏目，再看全文提及次数，
    # 最后才看年份，避免只按最新年份把更完整的旧材料挤掉。
    best_by_drug: dict[str, tuple[dict, dict, str]] = {}
    for record in all_cached:
        name_key = _normalize(str(record.get("drug_name") or ""))
        # 适应症准入：材料文本只能作为已批准/已纳入该病治疗药物的证据，不能反过来决定药物用途。
        if not name_key or name_key not in allowed_names:
            continue
        evidence = _record_evidence(record, terms)
        if not evidence:
            continue
        rank = (int(evidence["priority"]), int(evidence["hits"]), url_year(str(record.get("url") or "")))
        if name_key not in best_by_drug or rank > best_by_drug[name_key][0]:
            best_by_drug[name_key] = (rank, record, evidence)
    cached_groups = sorted(
        best_by_drug.items(),
        key=lambda item: (-item[1][0][0], -item[1][0][1], -item[1][0][2], str(item[1][1].get("file_name") or "")),
    )
    for name_key, (_rank, record, evidence) in cached_groups:
        if len(selected) >= limit:
            break
        selected_names.add(name_key)
        selected.append(_record_to_source(record, evidence))

    for candidate in candidates:
        if len(selected) >= limit:
            break
        generic = candidate["generic_name"]
        name_key = _normalize(generic)
        if name_key in selected_names:
            continue
        found: dict | None = None
        # 先试现有药品记录里自带的 NHSA PDF URL（如果尚未进缓存）
        for url in candidate["urls"]:
            if url in seen_urls:
                continue
            seen_urls.add(url)
            record = get_pdf_text_record(url, drug_name=generic)
            evidence = _record_evidence(record or {}, terms)
            if evidence:
                found = _record_to_source(record, evidence)
                break
        if found is None:
            # 再按药名去 NHSA 查（新药优先）
            found = _find_pdf_for_drug_via_nhsa(generic, terms, seen_urls)
        if found is not None:
            selected.append(found)
            selected_names.add(name_key)
    return selected, []


def find_drug_pdf_source_for_disease(name: str) -> tuple[dict | None, list[str]]:
    """兼容旧调用：只返回第一个药品申报 PDF 来源。"""
    sources, warnings = find_drug_pdf_sources_for_disease(name, limit=1)
    return (sources[0] if sources else None), warnings
