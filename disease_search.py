"""疾病在线信息检索（不写库）。

流程：读取用户提供的链接（网页 / PDF）→ 联网搜索补充资料 → LLM 按疾病业务表头整理 → 返回字段、逐字段来源和参考来源列表。
结果只在接口返回，不写入 diseases 表。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from urllib.parse import quote, urlparse, urlunparse

import fitz
import json_repair
import requests
from bs4 import BeautifulSoup

import deepseek_search
import drug_pdf_text
import llm_client
import usage_store
from disease_codes import match_disease_code
from disease_sources import DISEASE_SOURCES, local_path
from disease_schema import (
    EPIDEMIOLOGY_HEADERS,
    HEADERS,
    MULTI_VALUE_HEADERS,
    NUMERIC_UNITS,
    format_count_value,
)
from guideline_library import GUIDELINES

logger = logging.getLogger(__name__)


class DiseaseSearchError(RuntimeError):
    """检索/模型失败，需要返回给用户看的错误。"""


MAX_PROVIDED_LINKS = 8
MAX_WEB_SOURCES = 12
MAX_CONFIGURED_CHARS = 12000
MAX_PROVIDED_CHARS = 6000
MAX_WEB_CHARS = 2600
MAX_DRUG_PDF_CHARS = 6000
MAX_ENCYCLOPEDIA_SOURCES = 2
MAX_ENCYCLOPEDIA_CHARS = 4200
MAX_TOTAL_CHARS = 56000
MAX_FETCH_BYTES = 25 * 1024 * 1024

PDF_INFO_HEADERS = [f"药品申报信息中提及疾病信息{i}" for i in (1, 2, 3)]
SKIP_LLM_HEADERS = {"疾病ID", "疾病编码", "审核状态", "更新时间", *PDF_INFO_HEADERS}
LLM_HEADERS = [header for header in HEADERS if header not in SKIP_LLM_HEADERS]

FLAG_HEADER = "是否存在特定机构开展"
PATIENT_VOLUME_HEADER = "患者量"
COUNT_HEADERS = set(NUMERIC_UNITS)

WEB_QUERIES = (
    "{name} 诊疗指南 临床表现 诊断 治疗 用药",
    "{name} 中国 发病率 患病率 流行病学 统计",
    "{name} 疾病 分型 分期 各型占比 比例 症状 就诊科室 并发症",
    "{name} 英文缩写 英文名 高发人群 高发季节 预防 随访",
    "{name} 主要接诊科室 治疗周期 就诊频率 复诊 随访",
)

FETCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
}

GUIDELINE_SECTION_HINTS = (
    "定义", "概述", "流行病学", "病因", "发病机制", "临床表现", "症状", "体征",
    "诊断", "鉴别诊断", "分期", "分型", "治疗", "药物", "用药", "手术",
    "预后", "随访", "预防", "并发症", "高危",
)

KIND_LABELS = {
    "configured": "项目内置权威资料（官方指南/论文原文）",
    "drug_pdf": "药品 NHSA 申报资料 PDF（所治疗疾病基本情况）",
    "encyclopedia": "百科补充资料（仅用于主要接诊科室/治疗周期/就诊频率）",
    "user_link": "接口传入的链接",
    "web_search": "网上检索资料",
}

ENCYCLOPEDIA_URLS = (
    ("百度百科", "https://wapbaike.baidu.com/item/{kw}"),
    ("医学百科", "https://www.yixue.com/{kw}"),
)
ENCYCLOPEDIA_KEYWORDS = (
    "就诊科室", "主要科室", "治疗周期", "治疗时间", "疗程", "就诊频率", "复诊", "随访",
)

_URL_RE = re.compile(
    r"(?:https?://|www\.)[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+",
    re.IGNORECASE,
)
_COUNT_RE = re.compile(
    r"^\s*(?:约|大约|近|超过|逾|>|≥|~|～)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(万|亿)?\s*(?:人|例|人次|台|次)?\s*$"
)
_DROP_TAGS = [
    "script", "style", "noscript", "svg", "iframe", "canvas", "template",
    "form", "button", "input", "select", "textarea", "nav", "footer", "header", "aside",
]


# ---------------------------------------------------------------------------
# 链接与正文读取
# ---------------------------------------------------------------------------

def parse_links(raw) -> list[str]:
    """从字符串/数组里提取 http(s) 链接，去重并保持顺序。"""
    if raw is None:
        return []
    parts = raw if isinstance(raw, (list, tuple)) else [raw]
    found: list[str] = []
    for part in parts:
        text = str(part or "")
        for match in _URL_RE.findall(text):
            url = match.rstrip(".,;:!?)]}，。；：、）】》」』")
            if url.lower().startswith("www."):
                url = "https://" + url
            parsed = urlparse(url)
            if parsed.scheme in {"http", "https"} and parsed.netloc and url not in found:
                found.append(url)
    return found


def _canonical_url(url: str) -> str:
    parsed = urlparse(str(url or "").strip())
    if not parsed.scheme or not parsed.netloc:
        return str(url or "").strip()
    return urlunparse((
        parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/") or "/",
        parsed.params, parsed.query, "",
    ))


def _url_key(url: str) -> str:
    parsed = urlparse(_canonical_url(url))
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}" + (f"?{parsed.query}" if parsed.query else "")


def _clean_text(text: str) -> str:
    text = str(text or "").replace("\xa0", " ").replace("\u200b", "")
    lines: list[str] = []
    for line in text.splitlines():
        line = re.sub(r"[ \t\u3000]+", " ", line).strip()
        if not line:
            continue
        if lines and lines[-1] == line:
            continue
        lines.append(line)
    return "\n".join(lines)


def _html_to_text(html: str) -> tuple[str, str]:
    soup = BeautifulSoup(html, "html.parser")
    title = " ".join(soup.title.get_text(" ", strip=True).split()) if soup.title else ""
    for tag in soup(_DROP_TAGS):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    return title, _clean_text(root.get_text("\n", strip=True))


def _pdf_to_text(data: bytes) -> tuple[str, str]:
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        title = str((doc.metadata or {}).get("title") or "").strip()
        pages: list[str] = []
        total = 0
        for index in range(doc.page_count):
            text = doc.load_page(index).get_text("text") or ""
            if text.strip():
                pages.append(text)
                total += len(text)
            if total >= MAX_PROVIDED_CHARS * 2:
                break
        return title, _clean_text("\n".join(pages))
    finally:
        doc.close()


def _short_error(exc: Exception) -> str:
    message = str(exc).strip().replace("\n", " ")
    return f"{type(exc).__name__}: {message[:160]}" if message else type(exc).__name__


def _fetch_provided_source(url: str) -> dict:
    """读取单个用户链接；失败不抛异常，返回 ok=False 的结构。"""
    try:
        response = requests.get(url, headers=FETCH_HEADERS, timeout=20, allow_redirects=True)
        response.raise_for_status()
        content = response.content
        if len(content) > MAX_FETCH_BYTES:
            raise ValueError("文件过大")
        content_type = (response.headers.get("content-type") or "").lower()
        final_url = response.url or url
        is_pdf = (
            "pdf" in content_type
            or urlparse(final_url).path.lower().endswith(".pdf")
            or content[:5] == b"%PDF-"
        )
        if is_pdf:
            title, text = _pdf_to_text(content)
            title = title or urlparse(final_url).netloc
        else:
            if not response.encoding or response.encoding.lower() in {"iso-8859-1", "latin-1"}:
                response.encoding = response.apparent_encoding or "utf-8"
            title, text = _html_to_text(response.text)
            title = title or urlparse(final_url).netloc
        if len(text.strip()) < 30:
            raise ValueError("未读取到有效正文")
        return {"ok": True, "title": title, "url": final_url, "text": text}
    except Exception as exc:  # noqa: BLE001 - 单个链接失败要降级
        logger.warning("疾病检索读取链接失败 %s: %s", url, exc)
        return {"ok": False, "url": url, "error": _short_error(exc)}


def _collect_provided_sources(links: list[str]) -> tuple[list[dict], list[str]]:
    if not links:
        return [], []
    sources: list[dict] = []
    warnings: list[str] = []
    workers = min(4, len(links))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fetched = list(pool.map(_fetch_provided_source, links))
    for original, item in zip(links, fetched):
        if item.get("ok"):
            sources.append({
                "kind": "user_link",
                "title": item.get("title") or original,
                "url": _canonical_url(item.get("url") or original),
                "site_name": urlparse(item.get("url") or original).netloc,
                "date": "",
                "text": item.get("text") or "",
            })
        else:
            warnings.append(f"链接读取失败：{original}（{item.get('error') or '无法访问'}）")
    return sources, warnings


@lru_cache(maxsize=8)
def _load_local_pdf_pages(path_text: str) -> tuple[str, ...]:
    """读取本地归档指南的逐页文本（首次读取后缓存在进程内）。"""
    doc = fitz.open(path_text)
    try:
        return tuple((doc.load_page(index).get_text("text") or "") for index in range(doc.page_count))
    finally:
        doc.close()


def _guideline_excerpt(
    name: str, pages: tuple[str, ...], max_chars: int, *, title_matched: bool = False,
) -> str:
    """按疾病名筛出指南里真正提到该病的页，再优先取含高频字段词的页面。

    与指南标题匹配的病名直接采用；其余病名必须在这份指南里足够“专篇”（多页且反复出现），
    只是被顺带提及（如罕见病指南里提到某常见合并症）的不采用。
    """
    pattern = re.compile(re.escape(name), re.IGNORECASE)
    scored: list[tuple[int, int, str, int]] = []
    for index, text in enumerate(pages):
        if not text:
            continue
        occurrences = len(pattern.findall(text))
        if not occurrences:
            continue
        hits = sum(1 for keyword in GUIDELINE_SECTION_HINTS if keyword in text)
        scored.append((occurrences * 5 + hits, index, text, occurrences))
    if not scored:
        return ""
    total_occurrences = sum(item[3] for item in scored)
    if not title_matched and (len(scored) < 3 or total_occurrences < len(scored) * 2):
        return ""
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen = sorted(scored[:8], key=lambda item: item[1])
    per_page = max(800, max_chars // min(len(chosen), 8))
    budget = max_chars
    chunks: list[str] = []
    for _, index, text, _occurrences in chosen:
        if budget <= 0:
            break
        clean = _clean_text(text)
        if not clean:
            continue
        marker = f"（第{index + 1}页）\n"
        snippet = clean[: min(per_page, max(0, budget - len(marker)))]
        if not snippet:
            continue
        chunks.append(marker + snippet)
        budget -= len(marker) + len(snippet)
    return "\n\n".join(chunks)[:max_chars]


def _collect_configured_sources(name: str) -> tuple[list[dict], list[str]]:
    """把指南库登记的指南和 disease_sources.py 登记的论文作为优先来源。

    - 本地 PDF：按疾病名扫描页面，命中才作为来源，摘录相关页而非整本塞给模型；
    - 没有本地文件的登记来源：只在标题与疾病名相关时尝试读取登记的 pdf_url。
    """
    sources: list[dict] = []
    warnings: list[str] = []
    for entry in [*GUIDELINES, *DISEASE_SOURCES]:
        title = str(entry.get("name") or "")
        if entry.get("file"):
            try:
                path = local_path(entry)
                if not path.exists():
                    logger.warning("内置疾病来源文件不存在 %s: %s", entry.get("id"), path)
                    continue
                pages = _load_local_pdf_pages(str(path))
            except Exception as exc:  # noqa: BLE001 - 单个内置来源读取失败要降级
                logger.warning("内置疾病来源读取失败 %s: %s", entry.get("id"), exc)
                warnings.append(f"内置资料读取失败：{title}（{_short_error(exc)}）")
                continue
            title_matched = name in title or title in name
            excerpt = _guideline_excerpt(
                name, pages, MAX_CONFIGURED_CHARS, title_matched=title_matched,
            )
            if not excerpt:
                continue
            sources.append({
                "kind": "configured",
                "title": title,
                "url": str(entry.get("url") or ""),
                "site_name": str(entry.get("publisher") or ""),
                "date": str(entry.get("year") or ""),
                "text": excerpt,
            })
            continue
        # 没有本地文件的登记来源（如期刊论文）：只在标题与查询足够相关时尝试读取
        if not name or not title:
            continue
        related = name in title or title in name
        if not related and any(word in name for word in ("肿瘤", "癌症")):
            related = any(word in title for word in ("肿瘤", "癌症"))
        if not related:
            continue
        remote_url = str(entry.get("pdf_url") or entry.get("url") or "")
        if not remote_url:
            continue
        item = _fetch_provided_source(remote_url)
        if item.get("ok"):
            sources.append({
                "kind": "configured",
                "title": title,
                "url": str(entry.get("url") or remote_url),
                "site_name": str(entry.get("publisher") or ""),
                "date": str(entry.get("year") or ""),
                "text": item.get("text") or "",
            })
        else:
            warnings.append(f"内置资料读取失败：{title}（{item.get('error') or '无法读取'}）")
    return sources, warnings


def _encyclopedia_excerpt(text: str, limit: int) -> str:
    """百科全文太长时，优先保留导语和含科室/疗程/复诊等关键词的段落。"""
    text = _clean_text(text)
    if len(text) <= limit:
        return text
    lines = text.split("\n")
    chosen = set(range(min(4, len(lines))))
    for index, line in enumerate(lines):
        if any(keyword in line for keyword in ENCYCLOPEDIA_KEYWORDS):
            for offset in range(max(0, index - 2), min(len(lines), index + 8)):
                chosen.add(offset)
    picked: list[str] = []
    total = 0
    for index in sorted(chosen):
        line = lines[index]
        if total + len(line) + 1 > limit:
            break
        picked.append(line)
        total += len(line) + 1
    return ("\n".join(picked) if picked else text)[:limit]


def _collect_encyclopedia_sources(name: str) -> tuple[list[dict], list[str]]:
    """直接读取百度百科/医学百科疾病词条，作为三个描述性字段的补充来源。"""
    sources: list[dict] = []
    warnings: list[str] = []
    kw = quote(str(name or "").strip())
    for site, template in ENCYCLOPEDIA_URLS:
        url = template.format(kw=kw)
        item = _fetch_provided_source(url)
        if not item.get("ok"):
            logger.info("百科补充资料未读取到：%s「%s」%s", site, name, item.get("error") or "")
            continue
        excerpt = _encyclopedia_excerpt(item.get("text") or "", MAX_ENCYCLOPEDIA_CHARS)
        if len(excerpt.strip()) < 40:
            continue
        sources.append({
            "kind": "encyclopedia",
            "title": str(item.get("title") or "").strip() or f"{site}：{name}",
            "url": _canonical_url(item.get("url") or url),
            "site_name": site,
            "date": "",
            "text": excerpt,
        })
    return sources[:MAX_ENCYCLOPEDIA_SOURCES], warnings


def _search_web_sources(name: str, existing_urls: set[str]) -> tuple[list[dict], list[str]]:
    warnings: list[str] = []
    seen = set(existing_urls)
    groups: list[list[dict]] = []
    for template in WEB_QUERIES:
        query = template.format(name=name)
        try:
            results = deepseek_search.search(query, max_results=3, detail=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("疾病检索联网搜索失败 %s: %s", query, exc)
            warnings.append(f"网上检索失败一次：{query}（{_short_error(exc)}）")
            continue
        group: list[dict] = []
        for item in results:
            url = str(item.get("url") or "").strip()
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                continue
            key = _url_key(url)
            if key in seen:
                continue
            summary = str(item.get("summary") or "").strip()
            content = str(item.get("content") or "").strip()
            snippet = str(item.get("snippet") or "").strip()
            text = summary if len(summary) >= 60 else (content or summary or snippet)
            text = _clean_text(text)
            if len(text) < 30:
                continue
            seen.add(key)
            group.append({
                "kind": "web_search",
                "title": str(item.get("title") or "").strip() or url,
                "url": _canonical_url(url),
                "site_name": str(item.get("site_name") or "").strip() or parsed.netloc,
                "date": str(item.get("date") or "").strip(),
                "text": text,
                "query": query,
            })
        if group:
            groups.append(group)
    # 各查询轮流取结果，避免只取到第一个查询的资料。
    sources: list[dict] = []
    index = 0
    while len(sources) < MAX_WEB_SOURCES and any(len(group) > index for group in groups):
        for group in groups:
            if index < len(group) and len(sources) < MAX_WEB_SOURCES:
                sources.append(group[index])
        index += 1
    return sources, warnings


def _apply_budgets(sources: list[dict]) -> list[dict]:
    """先给内置资料、用户链接足额篇幅，再用剩余预算放网上检索摘要；最后统一编号。"""
    budget = MAX_TOTAL_CHARS
    kept: list[dict] = []
    for source in sources:
        if budget <= 0:
            break
        if source["kind"] == "configured":
            limit = MAX_CONFIGURED_CHARS
        elif source["kind"] == "drug_pdf":
            limit = MAX_DRUG_PDF_CHARS
        elif source["kind"] == "encyclopedia":
            limit = MAX_ENCYCLOPEDIA_CHARS
        elif source["kind"] == "user_link":
            limit = MAX_PROVIDED_CHARS
        else:
            limit = MAX_WEB_CHARS
        text = source["text"][: min(limit, budget)].strip()
        if not text:
            continue
        budget -= len(text)
        item = dict(source)
        item["text"] = text
        item["content_hash"] = hashlib.sha256(str(source.get("text") or "").encode("utf-8")).hexdigest()
        kept.append(item)
    for index, source in enumerate(kept, start=1):
        source["id"] = f"S{index}"
    return kept


# ---------------------------------------------------------------------------
# 模型整理
# ---------------------------------------------------------------------------

def _build_messages(name: str, sources: list[dict]) -> list[dict]:
    template = json.dumps({header: "" for header in LLM_HEADERS}, ensure_ascii=False, indent=1)
    blocks: list[str] = []
    for source in sources:
        lines = [
            f"[{source['id']}] 标题：{source['title']}",
            f"网址：{source['url']}",
            f"类型：{KIND_LABELS.get(source['kind'], '网上检索资料')}",
        ]
        if source.get("site_name"):
            lines.append(f"站点：{source['site_name']}")
        if source.get("date"):
            lines.append(f"日期：{source['date']}")
        lines.append("正文：")
        lines.append(source["text"])
        blocks.append("\n".join(lines))
    context = "\n\n".join(blocks)
    system = (
        "你是一个严谨的医药情报抽取助手。只依据用户给出的编号资料抽取疾病信息，"
        "不得使用资料之外的知识或猜测；资料可能来自网络检索摘要、科普页面或用户提供的文件，"
        "质量参差不齐，无法确认的内容必须留空。最终只输出一个 JSON 对象，不要输出 Markdown 代码块或解释。"
    )
    user = f"""疾病名称（用户输入）：{name}

请从下面的编号资料中整理疾病信息，输出一个 JSON 对象，结构如下：
{{
  "fields": {{ ... }},
  "field_sources": {{ "<表头>": ["S1", ...] }},
  "field_variants": {{
    "<表头>": [
      {{ "title": "该分型体系的简短题头（仅疾病分型需要，其他字段可省略）", "text": "该来源的版本", "sources": ["S1"] }},
      {{ "title": "另一分型体系的简短题头", "text": "另一来源的不同版本", "sources": ["S2"] }}
    ]
  }},
  "epidemiology": [
    {{ "患病率": "", "年发病率": "", "全国发病人数": "", "全国患病人数": "", "全国手术量": "",
       "全国住院人数": "", "全国就诊率": "", "诊断率": "", "预估全国年就诊患者量": "",
       "患者量": "", "统计年份": "", "统计口径": "", "source_ids": ["S1"] }}
  ],
  "used_sources": ["S1", ...]
}}

fields 必须包含下面列出的全部 {len(LLM_HEADERS)} 个表头（键名必须一字不改，所有值均为字符串）：
{template}

field_sources 把表头映射到所依据的资料编号数组，例如 {{"疾病简介": ["S1", "S2"]}}。只能引用下面出现过的编号，不确定就不要写。
field_variants 只在“同一字段的不同来源给出实质不同内容”时输出：按来源分别列出每个不同版本（每个版本只依据对应来源，不能把多个来源拼成一句），sources 填该版本的来源编号。没有差异的字段不要出现在 field_variants 里。注意：流行病学与统计的 12 个字段遇到多来源差异时，不要只写进 field_variants 或备注，必须放 epidemiology 的多行（每个来源/口径一行）。
epidemiology 数组用来放“流行病学与统计”的每一行数据：每行必须包含 患病率、年发病率、全国发病人数、全国患病人数、全国手术量、全国住院人数、全国就诊率、诊断率、预估全国年就诊患者量、患者量、统计年份、统计口径 这 12 个字段，外加 source_ids 数组。若只有一行数据就只放一行；若资料里同时有多个年份或口径（例如 2023 年患病率、2021 年发病率），要分别列出每一行，按统计年份从新到旧排序，并在“备注”说明各行的口径差异。fields 中的这 12 个统计字段取 epidemiology 的第一行（最新/最主要一行）。
used_sources 列出实际用到的资料编号。

填写规则：
0. 资料优先级：项目内置官方指南/论文原文 > 药品 NHSA 申报资料 PDF 的「所治疗疾病基本情况」原文 > 网上检索资料 > 百科补充资料。药品申报 PDF 属于企业申报资料，可用于疾病背景、流行病学、分型占比、高发人群、治疗现状等补充，引用时使用其来源编号；若与官方指南不一致，按规则 6 把所有版本/多行都展示。百科补充资料（百度百科、医学百科）只允许用于补充“主要接诊科室”“治疗周期”“就诊频率”这三个描述性字段，不得作为统计数字、患病率、发病率等关键数据的依据。内置指南里用“（第N页）”标出了页码，可在“备注”里注明依据的页码。
1. 只写资料中明确有依据的内容；资料没有提到的字段写空字符串 ""，不要凭自己的医学知识补充，不要猜测。
2. “疾病简介”用 2～4 句话概括；多个值用全角分号「；」分隔，不要用逗号、顿号。“分型占比”用“分型名称 百分比”的格式列出资料明确给出的各分型/亚型占比，多个用全角分号「；」分隔（例如 "T2高表达 70%；T2低表达 30%"）；资料没有明确比例就留空，不要自己计算或猜测。
3. 人数/台数类字段（全国发病人数、全国患病人数、全国手术量、全国住院人数、预估全国年就诊患者量、患者量）统一写成“数字+单位”，单位直接跟在数字后面，例如 "117600人"、"11.76万人"、"1.5万台"；不要用逗号、不要写“约”；资料只给纯数字时按人（手术量按台）补上单位；不确定就留空。统计单位不要写进表头。
4. 患病率、年发病率保留资料中的写法（如 "1.2%"、"42.90/10万"、"3066.8/10万"）。只要资料给出了明确的率/比例数值，就应填入对应字段，并用同一来源填写“统计年份”“统计口径”。除 fields 外，epidemiology 数组必须逐行列出每个年份/口径组合的 12 个统计字段，每行带 source_ids；同一行里的数字、年份、口径必须来自同一来源。多个年份或不同来源/口径并存时每一行都保留，fields 的统计字段取第一行。不同来源给出不同患病率/发病人数/患病人数等时，即使年份或口径不明，也要每个来源各自一行，不能只选一条把其他数字丢进备注。完全找不到口径才留空。
5. “是否存在特定机构开展”只能填 "是"、"否" 或 ""。
6. 不同来源的数字或说法不一致时，所有版本都要展示：流行病学与统计的数值差异必须按来源各占 epidemiology 一行（每行各自的 source_ids）；其他字段的差异放 field_variants 按来源并列。备注只用来写口径差异等补充说明，不能代替 epidemiology 多行或 field_variants 多版本，也不要只选一个版本丢掉其他版本。
7. “疾病ID”“疾病编码”“审核状态”“更新时间”不要填写（由系统处理）。
8. “主要接诊科室”“治疗周期”“就诊频率”若专业资料没写，可以明确引用百科补充资料（百度百科/医学百科）里的写法；其他字段不要用百科补充资料充当临床/统计依据。“治疗周期”若资料没有同名栏目，但明确写了需要长期/终身治疗、疗程 X 周/月、一般治疗多久等，可据此概括填写（如“长期规范治疗”“终身治疗”“疗程 4～8 周”）；“就诊频率”按资料中复诊/随访频次概括成简短结论（如“病情稳定后每 3 个月复诊 1 次”），不要整段照抄；资料完全没提才留空。
9. “主要治疗方式”只写治疗方式的类别，不写具体药物、方案细节或疗效描述；多个类别用全角分号「；」分隔。优先使用这些规范类别词：手术、化疗、放疗、靶向治疗、免疫疗法、内分泌治疗、药物治疗、中医治疗、介入治疗、支持治疗、对症治疗、康复治疗、心理治疗、移植治疗等。不要只写“非药物治疗”“手术治疗”这类笼统二分或重复词；资料提到支气管热成形术等具体非药物手段时，归入“手术”或“介入治疗”等具体类别，不要写“非药物治疗”。示例："手术；化疗；免疫疗法；药物治疗；中医治疗"。
10. “治疗方案”写具体治疗原则和路径，按分期/分型/阶段说明，例如早期/晚期、急性期/慢性期、是否手术、术后辅助治疗、放疗/化疗/靶向/免疫治疗如何组合等；尽量保留资料中的治疗顺序、适用条件和不同分期的差异，可以分号或换行分点，不要只写治疗类别。
11. “治疗药品名称”继续填写资料中的具体药品名称，多个用全角分号分隔，不要改写成治疗类别；“治疗手术名称”只填写资料中提到的具体手术/术式名称（如“肺叶切除术；全胸腔镜肺叶切除术；纵隔淋巴结清扫术”），多个用全角分号分隔，不要填“手术”这个泛类别，资料没有就留空。
12. “优先就诊医院类型”填写资料明确的就诊/确诊/治疗所需医院类型或等级（不列具体医院名称），例如 "三级综合医院；卒中中心/胸痛中心；神经专科医院"；若资料明确“只有三级医院及以上具备某设备/能力”，也要体现这一层级限制；资料没有推荐就留空，不要自己编医院等级。
13. “确诊所需设备/检查”填写确诊该疾病所需的关键设备或检查项目，多个用全角分号「；」分隔，例如 "头颅CT/MRI；CTA/MRA；DSA；颈动脉超声；心电图；实验室检查"；不要写治疗设备，资料没提到就留空。
14. “是否存在特定机构开展”用于回答该病的确诊/治疗是否只能在具备特定设备或资质的特定机构开展：资料明确提到专门的救治中心、专病中心、特定资质机构，或明确说明必须具备某设备/资质、只有某等级医院（如三级医院及以上）才有该设备/能力时填 "是"，并把机构名称/名单或设备、资质、医院等级限制写进“特定机构说明/备注”；资料只提到普通医院或没提到就留空，不要填 "否"，不要编造设备、名单或等级。例如资料写“只有三级医院以上有XX设备才能确诊”，可填：优先就诊医院类型 "三级医院"；是否存在特定机构开展 "是"；特定机构说明/备注 "确诊需XX设备，仅三级医院及以上具备"。
15. 同一字段如果不同来源给出了实质不同的说法（尤其是分型占比、治疗方案、治疗周期、就诊频率等）；流行病学与统计的 12 个字段除外，那些必须用 epidemiology 多行，详见规则 4、6），必须在 field_variants 中按来源分别列出所有不同版本。一个来源比另一个来源多出明确信息或细节、即使不矛盾也应视为不同版本，不能只保留最详细的一个而丢掉其他来源的独立原文。同一字段没有差异时只保留单一版本并合并来源编号，不要放进 field_variants。field_variants 的键必须是实际表头名称，sources 只写对应版本的来源编号。当字段是“疾病分型”时，每个版本必须带 title 字段：简洁的分型体系题头（如“病理学分型”“分子分型（ER/PR/HER2/Ki-67）”“精准分子分型（TNBC/SNF）”），题头中不要写来源编号。
16. fields 中每个值必须是字符串，不要用数组、布尔值或数字；epidemiology 行的 12 个统计字段也都是字符串。
17. 如果“流行病学与统计”的数字来自药品申报 PDF 的「所治疗疾病基本情况」且原文没有写明年份/口径，则对应 epidemiology 行的“统计年份”写 "未知"，“统计口径”写该 PDF 的文件名（来源标题中有）；原文明确写明年份或口径的照原文填写。其他来源未写年份的也写 "未知"，不要自己推断年份。
18. “疾病分型”只填写真正的病因/病理/临床表型或分子分型（如慢性阻塞性肺疾病的慢性支气管炎型、肺气肿型及混合表型）。GOLD 1～4 级气流受限严重度属于“疾病分期”；GOLD ABE 评估分组是症状和急性加重风险的综合评估/治疗分组，不是疾病分型，也不是疾病分期，不得写进“疾病分型”或“疾病分期”（确有必要只写在“备注”）。其他疾病的危险分层、严重度评分、治疗线分组同理，不能当成分型。
19. 首次提取必须尽量完整：输出前对照每一条编号资料逐字段自查全部表头，不能只抽摘要或只挑最显眼的几段。资料中明确写到的病因、分期、症状、检查、治疗方式、治疗原则/路径、具体药品、随访等细节都要进入相应字段；有信息却留空，或只写了其中一小部分，都属于漏抽。
20. 完整性优先于简洁：同一个字段可以按资料分点列出完整信息，不要为了短而删掉资料中明确的限定条件、适用人群、阶段差异或例外情况。“治疗方案”等字段如资料较长，按分号或换行分点完整保留；不能用一个来源的概述代替所有来源。
21. 不得把不同来源的原文合并成一句再当作某一个来源的版本；不同来源的内容分别放在 field_variants（统计字段放 epidemiology 多行）。如果同一来源在不同段落补充了同一字段的内容，应合并为该来源的完整版本。
22. “患者就诊旅程”按医院等级/机构层级说明患者从确诊、治疗到随访需要在哪一级医院完成，格式如 "三级医院：确诊→手术→随访；二级医院：随访"；具体层级、环节和用词以资料明确内容为准，可替换为更精准的环节词（如初筛、确诊、手术、放疗/化疗、复查、长期随访）；资料没有提到医院层级或就诊路径就留空，不要编造。
23. 字段间保持一致：若资料明确“需XX设备才能确诊、只有三级医院以上有该设备”，请把有依据的部分同时反映在“确诊所需设备/检查”“优先就诊医院类型”“是否存在特定机构开展”“特定机构说明/备注”和“患者就诊旅程”中；资料没依据的字段不要硬填。
24. 若资料没有直接写医院等级或机构限制，但明确列出确诊/治疗所需的设备、检查、手术或治疗方式，可按常见能力层级推断并填写“优先就诊医院类型”“是否存在特定机构开展”“特定机构说明/备注”“患者就诊旅程”：需要组织病理/活检/免疫组化/分子或基因检测、影像引导穿刺、MRI/PET-CT/ECT、放疗、移植或复杂手术等条件者，通常为三级医院或具备相应设备与资质的专科医院；常规影像（超声/X线/CT）、肺功能、常规化验、稳定期随访等可在二级及以上或基层医疗机构完成；初筛、转诊、健康管理、稳定期随访可在乡镇卫生院/社区完成。二级医院差异大，只有具备相应设备、病理和手术条件时才承担相应环节。推断性内容统一用“通常/建议/具备相应条件”等措辞，不编造具体医院名单；若资料原文已写明医院等级或机构限制，优先按原文。field_sources 可引用作为推断依据的设备/检查/治疗字段来源编号。

===== 参考资料开始 =====
{context}
===== 参考资料结束 =====
"""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _cell_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple)):
        parts = [_cell_text(item) for item in value]
        return "；".join(part for part in parts if part)
    if isinstance(value, dict):
        for key in ("value", "text", "content", "answer"):
            if key in value:
                return _cell_text(value[key])
        return ""
    text = str(value).strip()
    if text.lower() in {"", "null", "none", "nan", "n/a", "na", "nil", "-", "—", "暂无", "未知", "不详"}:
        return ""
    return text


def _normalise_multi(text: str) -> str:
    parts: list[str] = []
    for part in re.split(r"[;；,，、\r\n]+", text or ""):
        part = part.strip()
        if part and part not in parts:
            parts.append(part)
    return "；".join(parts)


def _normalise_count(value: str, header: str = "全国发病人数") -> str:
    """把人数/台数解析后统一成“数字+单位”的展示值，例如 4570万 → 4570万人。"""
    text = str(value or "").strip().replace("，", ",")
    if not text:
        return ""
    match = _COUNT_RE.fullmatch(text)
    if not match:
        return ""
    number = float(match.group(1).replace(",", ""))
    multiplier = {"万": 10_000, "亿": 100_000_000}.get(match.group(2), 1)
    result = number * multiplier
    if abs(result - round(result)) > 1e-6:
        return ""
    return format_count_value(int(round(result)), NUMERIC_UNITS.get(header, "人"))


def _normalise_volume(value: str) -> str:
    """患者量：同样把单位写在数值后面；已经是文字描述的保留原文。"""
    text = _cell_text(value)
    if not text:
        return ""
    parsed = _normalise_count(text, PATIENT_VOLUME_HEADER)
    if parsed:
        return parsed
    if any(unit in text for unit in ("人", "例", "万", "亿", "次")):
        return text
    return text + "人"


def _normalise_stats_rows(raw_rows, valid_ids: set[str]) -> list[dict]:
    """规范化 epidemiology 数组：12 个统计字段 + source_ids。"""
    if not isinstance(raw_rows, list):
        return []
    rows: list[dict] = []
    for raw in raw_rows:
        if not isinstance(raw, dict):
            continue
        row: dict = {}
        for header in EPIDEMIOLOGY_HEADERS:
            value = _cell_text(raw.get(header))
            if header in NUMERIC_UNITS:
                value = _normalise_count(value, header) if value else ""
            elif header == PATIENT_VOLUME_HEADER:
                value = _normalise_volume(value)
            row[header] = value
        row["source_ids"] = _coerce_citations(
            raw.get("source_ids") or raw.get("sources") or raw.get("_sources"), valid_ids,
        )
        has_measure = any(row[header] for header in EPIDEMIOLOGY_HEADERS if header not in ("统计年份", "统计口径"))
        if has_measure and not row["统计年份"]:
            row["统计年份"] = "未知"
        if any(row[header] for header in EPIDEMIOLOGY_HEADERS):
            rows.append(row)
    return rows


def _normalise_flag(value: str) -> str:
    text = str(value or "").strip().lower()
    if text in {"是", "有", "开展", "1", "true", "yes"}:
        return "是"
    if text in {"否", "无", "未开展", "0", "false", "no"}:
        return "否"
    if "未开展" in text or "没有" in text or "否" in text:
        return "否"
    if "是" in text or "开展" in text:
        return "是"
    return ""


def _coerce_citations(value, valid_ids: set[str]) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    ids: list[str] = []
    for item in items:
        for candidate in re.findall(r"S\d+", str(item)):
            if candidate in valid_ids and candidate not in ids:
                ids.append(candidate)
    return ids


def _normalise_field_variants(raw_variants, valid_ids: set[str]) -> dict[str, list[dict]]:
    """解析同一字段的多来源差异版本；只有两个以上不同文本才保留。"""
    if not isinstance(raw_variants, dict):
        return {}
    excluded = set(EPIDEMIOLOGY_HEADERS) | {"疾病名称"}
    result: dict[str, list[dict]] = {}
    for header in HEADERS:
        if header in excluded or header in SKIP_LLM_HEADERS:
            continue
        items = raw_variants.get(header)
        if not isinstance(items, list):
            continue
        unique: dict[str, dict] = {}
        for item in items:
            if isinstance(item, dict):
                text = _cell_text(
                    item.get("text") or item.get("value") or item.get("content") or item.get("answer") or ""
                )
                source_ids = _coerce_citations(
                    item.get("sources") or item.get("source_ids") or item.get("source"), valid_ids,
                )
                title = _cell_text(item.get("title") or item.get("label") or item.get("name") or "")
            elif isinstance(item, str):
                text = _cell_text(item)
                source_ids = []
                title = ""
            else:
                continue
            if not text:
                continue
            if header in MULTI_VALUE_HEADERS:
                text = _normalise_multi(text)
            if header in COUNT_HEADERS:
                text = _normalise_count(text, header)
            if header == PATIENT_VOLUME_HEADER:
                text = _normalise_volume(text)
            if header == FLAG_HEADER:
                text = _normalise_flag(text)
            key = re.sub(r"\s+", "", text)
            if not key:
                continue
            if key in unique:
                existing = unique[key]
                for sid in source_ids:
                    if sid not in existing["sources"]:
                        existing["sources"].append(sid)
                if title and not existing.get("title"):
                    existing["title"] = title[:80]
            else:
                entry = {"text": text, "sources": list(source_ids)}
                if title:
                    entry["title"] = title[:80]
                unique[key] = entry
        if len(unique) >= 2:
            result[header] = list(unique.values())
    return result


def _disease_atlas_enabled() -> bool:
    return str(os.getenv("DISEASE_ATLAS_AUTOGEN", "1")).strip().lower() not in {"0", "false", "off", "no"}


def _fallback_variant_title(text: str, index: int) -> str:
    if re.search(r"非浸润性癌|浸润性特殊癌|浸润性非特殊癌|病理分型", text):
        return "病理学分型"
    if re.search(r"TNBC|SNF|复旦分型", text):
        return "精准分子分型（TNBC/SNF）"
    if re.search(r"ER|PR|HER2|Ki-?67|管腔", text, flags=re.IGNORECASE):
        return "分子分型（ER/PR/HER2/Ki-67）"
    if "组织学" in text:
        return "组织学分型"
    return f"分型 {index + 1}"


_ATLAS_STRUCTURE_PROMPT = """你是医学信息结构化助手。请把给定的“疾病分型”文本整理成树状分类结构，只能使用给定文本中的信息，不得补充文本没有的分型、亚型、数字或结论。

疾病名称：{name}
输入分型（每项含 variant_index、title、text）：
{payload}

输出 JSON 对象：
{{
  "atlases": [
    {{
      "variant_index": 0,
      "title": "沿用输入的 title；输入没有 title 时用简短分型题头",
      "branches": [
        {{
          "label": "一级分类/类别（尽量短）",
          "detail": "该类别下的说明、占比、特点或补充；没有就留空",
          "children": [
            {{"label": "二级亚型/条目（尽量短）", "detail": "补充说明；没有就留空"}}
          ]
        }}
      ]
    }}
  ]
}}

要求：
1. 每个输入项都输出一条，variant_index 与输入一致，不遗漏、不合并。
2. 如果原文明确有分层（如“X分为A、B、C”），把 A/B/C 放入一级 branches；如果每类下还有亚型或条目，放入该 branch 的 children；没有更细层级时 children 留空数组。
3. 如果原文只是并列的分型/类别，全部放进 branches，children 留空；不要把整段原文作为唯一 branch。
4. label 少于 40 字，detail 少于 200 字，保持原文顺序。
5. 只输出 JSON，不要 Markdown。
"""


def _normalise_atlas_branches(raw_branches) -> list[dict]:
    if not isinstance(raw_branches, list):
        return []
    branches: list[dict] = []
    for raw in raw_branches:
        if not isinstance(raw, dict):
            continue
        label = _cell_text(raw.get("label") or raw.get("name") or raw.get("title") or "")
        if not label:
            continue
        detail = _cell_text(raw.get("detail") or raw.get("description") or "")
        children: list[dict] = []
        raw_children = raw.get("children")
        if isinstance(raw_children, list):
            for raw_child in raw_children[:16]:
                if isinstance(raw_child, dict):
                    child_label = _cell_text(
                        raw_child.get("label") or raw_child.get("name") or raw_child.get("title") or ""
                    )
                    child_detail = _cell_text(
                        raw_child.get("detail") or raw_child.get("description") or ""
                    )
                else:
                    child_label = _cell_text(raw_child)
                    child_detail = ""
                if not child_label:
                    continue
                children.append({"label": child_label[:60], "detail": child_detail[:300]})
        branches.append({"label": label[:60], "detail": detail[:400], "children": children})
        if len(branches) >= 12:
            break
    return branches


def _generate_disease_atlases(
    name: str, fields: dict, field_variants: dict, field_sources: dict,
) -> list[dict]:
    """按“疾病分型”的各个版本或单版本正文，生成可渲染的树状结构；失败由调用方降级。"""
    variants = field_variants.get("疾病分型") if isinstance(field_variants, dict) else None
    items: list[dict] = []
    if isinstance(variants, list) and len(variants) >= 2:
        for index, variant in enumerate(variants):
            if not isinstance(variant, dict):
                continue
            text = _cell_text(variant.get("text"))
            if not text:
                continue
            title = _cell_text(variant.get("title")) or _fallback_variant_title(text, index)
            items.append({
                "variant_index": index,
                "mode": "variant",
                "title": title,
                "text": text[:6000],
                "sources": [str(sid) for sid in (variant.get("sources") or [])],
            })
    elif fields.get("疾病分型"):
        text = _cell_text(fields.get("疾病分型"))
        if text:
            items.append({
                "variant_index": 0,
                "mode": "single",
                "title": "疾病分型",
                "text": text[:6000],
                "sources": [str(sid) for sid in (field_sources.get("疾病分型") or [])],
            })
    if not items:
        return []
    payload = json.dumps(
        [{"variant_index": item["variant_index"], "title": item["title"], "text": item["text"]} for item in items],
        ensure_ascii=False,
    )
    messages = [
        {"role": "system", "content": "你是严谨的医学信息结构化助手，只输出一个 JSON 对象。"},
        {"role": "user", "content": _ATLAS_STRUCTURE_PROMPT.format(name=name, payload=payload)},
    ]
    scene_token = usage_store.set_scene("disease")
    try:
        result = llm_client.chat(
            messages,
            stage="disease_atlas",
            json_mode=True,
            timeout=120,
            temperature=0.0,
            max_tokens=4500,
            max_attempts=1,
            raise_on_error=True,
        )
    finally:
        usage_store.reset_scene(scene_token)
    text = str(getattr(result, "text", "") or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    parsed = json_repair.loads(text)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("atlases"), list):
        return []
    branches_by_index: dict[int, list[dict]] = {}
    for raw in parsed["atlases"]:
        if not isinstance(raw, dict):
            continue
        try:
            index = int(raw.get("variant_index"))
        except (TypeError, ValueError):
            continue
        branches = _normalise_atlas_branches(raw.get("branches"))
        if branches:
            branches_by_index[index] = branches
    atlases: list[dict] = []
    for item in items:
        branches = branches_by_index.get(item["variant_index"])
        if not branches:
            continue
        atlases.append({
            "variant_index": item["variant_index"],
            "mode": item["mode"],
            "title": item["title"],
            "sources": item["sources"],
            "branches": branches,
        })
    return atlases


def _completeness_audit_enabled() -> bool:
    return str(os.getenv("DISEASE_COMPLETENESS_AUDIT", "1")).strip().lower() not in {"0", "false", "off", "no"}


def _normalise_extracted_field_value(header: str, value) -> str:
    text = _cell_text(value)
    if header in MULTI_VALUE_HEADERS:
        text = _normalise_multi(text)
    elif header in COUNT_HEADERS:
        text = _normalise_count(text, header)
    elif header == PATIENT_VOLUME_HEADER:
        text = _normalise_volume(text)
    elif header == FLAG_HEADER:
        text = _normalise_flag(text)
    return text


_COMPLETENESS_REVIEW_PROMPT = """现在对你刚才的输出做一次严格的“查漏补缺”复核，只依据上面的编号资料，不得使用资料之外的知识。

逐项检查全部表头（不只是空字段；已填但明显只写了一半、漏掉限定条件或漏掉某些资料明确内容的也要检查），重点检查疾病简介、疾病分期、疾病分型、疾病症状、确诊方式与检查、患者就诊旅程、治疗方案、治疗药品名称、随访等。

要求：
1. 只有当你确认资料中有明确依据、而上一轮输出漏掉或写得不完整时，才在 field_updates 里给出该字段的“完整替换值”（不是增量片段）。
2. 已有值完整正确就不要输出；不要为了文风或同义改写而输出。不得编造资料没有的内容。
3. field_sources 给出每个 field_updates 字段所依据的来源编号数组，必须来自上面的编号；没有可靠来源编号的不要提出更新。
4. 不要输出疾病名称、疾病ID、疾病编码、审核状态、更新时间、备注的更新。
5. 不要输出 Markdown、代码块或解释，只输出一个 JSON 对象，格式：
{
  "field_updates": {"<表头>": "<完整替换值>"},
  "field_sources": {"<表头>": ["S1"]},
  "notes": ["可选：复查说明，简短"]
}
如果复核后没有需要补充或修正的字段，输出 {"field_updates": {}, "field_sources": {}, "notes": []}。
"""


def _run_completeness_audit(
    name: str,
    messages: list[dict],
    raw_text: str,
    fields: dict,
    field_sources: dict,
    field_variants: dict,
    valid_ids: set[str],
) -> dict:
    """首轮抽取后的独立复核，只补有有效来源依据的遗漏/不完整字段。"""
    audit_messages = [
        *messages,
        {"role": "assistant", "content": raw_text},
        {"role": "user", "content": _COMPLETENESS_REVIEW_PROMPT},
    ]
    try:
        review_result = llm_client.chat(
            audit_messages, stage="disease_search_audit", json_mode=True,
            timeout=150, temperature=0.0, max_tokens=7000, max_attempts=1,
            raise_on_error=True,
        )
    except Exception as exc:  # noqa: BLE001 - 复核失败降级保留首轮结果
        logger.warning("疾病完整性复核失败「%s」: %s", name, exc)
        return {"enabled": True, "ran": False, "fields_updated": [], "notes": []}
    review_text = str(getattr(review_result, "text", "") or "").strip()
    if review_text.startswith("```"):
        review_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", review_text, flags=re.DOTALL).strip()
    try:
        review = json_repair.loads(review_text)
    except Exception as exc:  # noqa: BLE001 - 复核结果无法解析时不改首轮结果
        logger.warning("疾病完整性复核结果无法解析「%s」: %s", name, exc)
        return {"enabled": True, "ran": True, "fields_updated": [], "notes": []}
    if not isinstance(review, dict):
        return {"enabled": True, "ran": True, "fields_updated": [], "notes": []}
    updates = review.get("field_updates") if isinstance(review.get("field_updates"), dict) else {}
    review_sources = review.get("field_sources") if isinstance(review.get("field_sources"), dict) else {}
    updated_headers: list[str] = []
    for header in LLM_HEADERS:
        if header == "疾病名称" or header in field_variants or header not in updates:
            continue
        value = _normalise_extracted_field_value(header, updates.get(header))
        if not value or value == fields.get(header, ""):
            continue
        source_ids = _coerce_citations(review_sources.get(header), valid_ids)
        if not source_ids:
            continue
        fields[header] = value
        field_sources[header] = source_ids
        updated_headers.append(header)
    raw_notes = review.get("notes")
    if isinstance(raw_notes, str):
        raw_notes = [raw_notes]
    elif not isinstance(raw_notes, list):
        raw_notes = []
    notes = [str(note).strip()[:300] for note in raw_notes if str(note).strip()][:5]
    return {
        "enabled": True,
        "ran": True,
        "fields_updated": updated_headers,
        "notes": notes,
        "model": getattr(review_result, "model", ""),
    }


_DRUG_ING_MARKERS = ("注射液", "注射剂", "冻干粉", "粉针", "片剂", "胶囊", "颗粒", "口服溶液", "乳膏", "凝胶", "喷雾剂", "吸入剂", "栓剂", "贴剂", "滴眼液")


def _drug_compare_key(value: str) -> str:
    """药品名去重用的宽松键：忽略空格、括号内商品名和常见剂型后缀。"""
    text = drug_pdf_text._normalize(value)
    text = re.sub(r"[\(（][^\)）]*[\)）]", "", text)
    for marker in _DRUG_ING_MARKERS:
        if marker in text and len(text) > len(marker):
            text = text.split(marker, 1)[0]
            break
    text = re.sub(r"(片|胶囊|颗粒|丸|散|糖浆|乳膏|软膏|凝胶|贴|栓)$", "", text)
    return text


def _supplement_treatment_drugs(name: str, fields: dict) -> list[str]:
    """用本地已入库药品表补充“治疗药品名称”，只追加、不覆盖模型结果。"""
    values = [name, fields.get("疾病名称"), fields.get("英文缩写")]
    values.extend(re.split(r"[;；,，、\r\n]+", str(fields.get("疾病别名") or "")))
    terms = []
    for value in values:
        normalized = drug_pdf_text._normalize(value)
        if len(normalized) >= 2 and normalized not in terms:
            terms.append(normalized)
    if not terms:
        return []
    try:
        from db import SessionLocal
        from models import Drug
    except Exception as exc:  # noqa: BLE001
        logger.warning("治疗药品名称读取本地药品表失败: %s", exc)
        return []
    try:
        with SessionLocal() as session:
            rows = (
                session.query(Drug)
                .filter(Drug.status == "APPROVED", Drug.is_deleted == False)  # noqa: E712
                .order_by(Drug.id.asc())
                .all()
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("治疗药品名称读取本地药品表失败: %s", exc)
        return []
    existing_text = str(fields.get("治疗药品名称") or "").strip()
    existing = [
        _drug_compare_key(item)
        for item in re.split(r"[;；,，、\r\n]+", existing_text)
        if item.strip()
    ]
    added: list[str] = []
    for row in rows:
        blob = drug_pdf_text._normalize(" ".join([
            str(row.indication_short or ""), str(row.indication_subtype or ""),
            str(row.indication_full or ""),
        ]))
        if not any(term in blob for term in terms):
            continue
        generic = str(row.generic_name or "").strip()
        key = _drug_compare_key(generic)
        if not generic or not key or key in existing:
            continue
        existing.append(key)
        added.append(generic)
    if added:
        fields["治疗药品名称"] = "；".join(([existing_text] if existing_text else []) + added)
    return added


def _collect_drug_pdf_sources(name: str) -> tuple[list[dict], list[str]]:
    """疾病检索的药品申报 PDF 来源：先缓存，再按药名找 NHSA，最多 3 个不同药品。"""
    try:
        return drug_pdf_text.find_drug_pdf_sources_for_disease(name, limit=3)
    except Exception as exc:  # noqa: BLE001 - PDF 来源失败不能影响整次疾病检索
        logger.warning("药品申报PDF来源检索失败「%s」: %s", name, exc)
        return [], []


def run_disease_search(name: str, raw_links=None) -> dict:
    """执行一次疾病在线检索（同步）。前端接口在线程池里调用。"""
    started = time.monotonic()
    name = str(name or "").strip()
    if not name:
        raise ValueError("请输入疾病名称")
    if len(name) > 100:
        raise ValueError("疾病名称过长")

    if isinstance(raw_links, str) and not raw_links.strip():
        raw_links = None
    links = parse_links(raw_links)
    if raw_links and not links:
        raise ValueError("没有识别到有效的参考资料链接（需要 http/https 链接）")
    if len(links) > MAX_PROVIDED_LINKS:
        raise ValueError(f"一次最多提供 {MAX_PROVIDED_LINKS} 个链接")

    configured, configured_warnings = _collect_configured_sources(name)
    provided, provided_warnings = _collect_provided_sources(links)
    drug_pdf_sources, drug_pdf_warnings = _collect_drug_pdf_sources(name)
    encyclopedia, encyclopedia_warnings = _collect_encyclopedia_sources(name)
    warnings = configured_warnings + provided_warnings + drug_pdf_warnings + encyclopedia_warnings
    existing = {_url_key(source["url"]) for source in configured + drug_pdf_sources + provided + encyclopedia}
    scene_token = usage_store.set_scene("disease")
    try:
        web_sources, web_warnings = _search_web_sources(name, existing)
    finally:
        usage_store.reset_scene(scene_token)
    warnings.extend(web_warnings)
    sources = _apply_budgets(configured + drug_pdf_sources + provided + encyclopedia + web_sources)

    if not sources:
        detail = "；".join(warnings) if warnings else "网上检索没有返回可用结果"
        raise DiseaseSearchError(f"没有获取到可用的疾病资料，请稍后重试或改用更具体的疾病名称（{detail}）")

    logger.info(
        "疾病在线检索「%s」：内置资料 %s 个，药品PDF %s 个，用户链接 %s 个（成功 %s），百科 %s 个，网上资料 %s 个，总资料 %s 个",
        name, len(configured), len(drug_pdf_sources), len(links), len(provided), len(encyclopedia),
        len(web_sources), len(sources),
    )

    messages = _build_messages(name, sources)
    try:
        result = llm_client.chat(
            messages,
            stage="disease_search",
            json_mode=True,
            timeout=150,
            temperature=0.1,
            max_tokens=8000,
            max_attempts=2,
            raise_on_error=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("疾病在线检索模型调用失败「%s」: %s", name, exc)
        raise DiseaseSearchError("模型整理失败，请稍后重试") from exc
    if result is None or not str(result.text or "").strip():
        raise DiseaseSearchError("模型没有返回内容，请稍后重试")

    raw_text = str(result.text).strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()
    try:
        payload = json_repair.loads(raw_text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("疾病在线检索模型返回无法解析「%s」: %s", name, raw_text[:200])
        raise DiseaseSearchError("模型返回的结果无法解析，请重试") from exc
    if not isinstance(payload, dict):
        raise DiseaseSearchError("模型返回的结果格式不正确，请重试")

    fields_raw = payload.get("fields")
    if not isinstance(fields_raw, dict):
        if any(header in payload for header in LLM_HEADERS):
            fields_raw = payload
        else:
            fields_raw = {}
    if not fields_raw:
        raise DiseaseSearchError("模型没有从资料中整理出字段，请稍后重试")

    fields = {header: "" for header in HEADERS}
    for header in LLM_HEADERS:
        fields[header] = _cell_text(fields_raw.get(header))
    for header in MULTI_VALUE_HEADERS:
        if header in fields and fields[header]:
            fields[header] = _normalise_multi(fields[header])
    for header in COUNT_HEADERS:
        if fields[header]:
            fields[header] = _normalise_count(fields[header], header)
    if fields.get(PATIENT_VOLUME_HEADER):
        fields[PATIENT_VOLUME_HEADER] = _normalise_volume(fields[PATIENT_VOLUME_HEADER])
    fields[FLAG_HEADER] = _normalise_flag(fields[FLAG_HEADER])
    if not fields["疾病名称"]:
        fields["疾病名称"] = name

    valid_ids = {source["id"] for source in sources}
    raw_field_sources = payload.get("field_sources")
    if not isinstance(raw_field_sources, dict):
        raw_field_sources = {}
    field_sources: dict[str, list[str]] = {}
    for header in HEADERS:
        ids = _coerce_citations(raw_field_sources.get(header), valid_ids)
        if ids:
            field_sources[header] = ids

    # 药品申报 PDF 的「所治疗疾病基本情况」原文，按顺序放入 3 个专用字段
    pdf_sources_in_result = [source for source in sources if source.get("kind") == "drug_pdf"]
    for index, pdf_source in enumerate(pdf_sources_in_result[:3], start=1):
        header = PDF_INFO_HEADERS[index - 1]
        # 专属字段照搬申报材料原文；用于模型的 text 受预算截断，这里取独立的原文副本。
        text = str(pdf_source.get("field_text") or pdf_source.get("text") or "").strip()
        if not text:
            continue
        fields[header] = text
        field_sources[header] = [pdf_source["id"]]

    field_variants = _normalise_field_variants(payload.get("field_variants"), valid_ids)
    for header, variants in field_variants.items():
        union_ids: list[str] = []
        # 正文直接保存各来源版本原文，不混入机器标签；来源编号单独存 field_sources，
        # 页面用可点击的来源链接展示，field_variants 保留逐版本来源对应关系。
        for variant in variants:
            for sid in variant["sources"]:
                if sid not in union_ids:
                    union_ids.append(sid)
        fields[header] = "\n".join(variant["text"] for variant in variants)
        if union_ids:
            field_sources[header] = union_ids

    raw_epi = payload.get("epidemiology")
    if raw_epi is None:
        raw_epi = payload.get("stats_rows") or payload.get("statistics")
    epidemiology = _normalise_stats_rows(raw_epi, valid_ids)
    drug_pdf_by_id = {source["id"]: source for source in sources if source.get("kind") == "drug_pdf"}

    def _fill_pdf_scope(row: dict) -> None:
        if row.get("统计口径"):
            return
        for sid in row.get("source_ids") or []:
            source = drug_pdf_by_id.get(sid)
            if source:
                row["统计口径"] = source.get("file_name") or source.get("title") or ""
                return

    for row in epidemiology:
        _fill_pdf_scope(row)
    if epidemiology:
        primary_stats = epidemiology[0]
        for header in EPIDEMIOLOGY_HEADERS:
            value = primary_stats.get(header) or fields.get(header, "")
            if not value:
                continue
            primary_stats[header] = value
            fields[header] = value
        if not primary_stats.get("source_ids"):
            fallback_ids: list[str] = []
            for header in EPIDEMIOLOGY_HEADERS:
                for sid in field_sources.get(header, []):
                    if sid not in fallback_ids:
                        fallback_ids.append(sid)
            primary_stats["source_ids"] = fallback_ids
            _fill_pdf_scope(primary_stats)
        for header in EPIDEMIOLOGY_HEADERS:
            if fields.get(header) and not field_sources.get(header) and primary_stats.get("source_ids"):
                field_sources[header] = list(primary_stats["source_ids"])
    else:
        primary_stats = {header: fields.get(header, "") for header in EPIDEMIOLOGY_HEADERS}
        fallback_ids = []
        for header in EPIDEMIOLOGY_HEADERS:
            for sid in field_sources.get(header, []):
                if sid not in fallback_ids:
                    fallback_ids.append(sid)
        primary_stats["source_ids"] = fallback_ids
        if any(primary_stats.get(h) for h in EPIDEMIOLOGY_HEADERS if h not in ("统计年份", "统计口径")) and not primary_stats.get("统计年份"):
            primary_stats["统计年份"] = "未知"
        _fill_pdf_scope(primary_stats)
        if any(primary_stats.get(header) for header in EPIDEMIOLOGY_HEADERS):
            epidemiology = [primary_stats]

    completeness_audit = {"enabled": _completeness_audit_enabled(), "ran": False, "fields_updated": [], "notes": []}
    if completeness_audit["enabled"]:
        completeness_audit = _run_completeness_audit(
            name, messages, raw_text, fields, field_sources, field_variants, valid_ids,
        )
        if completeness_audit.get("fields_updated"):
            logger.info(
                "疾病「%s」首次完整性复核补充字段：%s",
                name, "；".join(completeness_audit["fields_updated"]),
            )

    declared_used = _coerce_citations(payload.get("used_sources"), valid_ids)

    # 疾病编码：用用户提供的国家医保局疾病编码字典匹配；模型完全不参与编码生成。
    code_match = None
    try:
        alias_text = fields.get("疾病别名", "")
        aliases = [
            item.strip()
            for item in re.split(r"[;；,，、\r\n]+", alias_text)
            if item.strip()
        ]
        abbreviations = [fields["英文缩写"]] if fields.get("英文缩写") else []
        code_match = match_disease_code(
            name,
            canonical_name=fields.get("疾病名称", ""),
            aliases=aliases,
            abbreviations=abbreviations,
        )
    except Exception as exc:  # noqa: BLE001 - 编码字典匹配失败不能影响整次疾病检索
        logger.warning("疾病编码匹配失败「%s」: %s", name, exc)
    if code_match:
        fields["疾病编码"] = code_match["code"]
        field_sources.pop("疾病编码", None)
        if code_match.get("ambiguous"):
            candidates = "；".join(code_match.get("candidates", [])[:3])
            warnings.append(f"疾病编码匹配到多个候选码：{candidates}，当前采用 {code_match['code']}，请核对")

    # 治疗药品名称：模型结果之后再并上本地药品表命中项；只追加去重，不改引用归属。
    try:
        added_drugs = _supplement_treatment_drugs(name, fields)
        if added_drugs:
            logger.info("疾病「%s」治疗药品名称由本地药品表补充：%s", name, "；".join(added_drugs))
    except Exception as exc:  # noqa: BLE001
        logger.warning("疾病「%s」治疗药品名称联动药品表失败：%s", name, exc)

    disease_atlases: list[dict] = []
    if _disease_atlas_enabled():
        try:
            disease_atlases = _generate_disease_atlases(name, fields, field_variants, field_sources)
        except Exception as exc:  # noqa: BLE001 - 图谱失败不能影响疾病检索
            logger.warning("疾病图谱自动生成失败「%s」: %s", name, exc)
            warnings.append("疾病分型图谱自动生成失败，已跳过（不影响字段检索）")

    used_ids = set(declared_used)
    for ids in field_sources.values():
        used_ids.update(ids)
    used_ids &= valid_ids

    filled_count = sum(1 for header in HEADERS if fields.get(header) not in ("", None))
    if filled_count <= 3:
        warnings.append("模型从资料中只整理出很少的字段，建议补充更完整的指南或资料链接后重试")

    logger.info(
        "疾病在线检索完成「%s」：填充 %s/%s 字段，耗时 %.1fs",
        name, filled_count, len(HEADERS), time.monotonic() - started,
    )
    return {
        "query": name,
        "disease_name": fields["疾病名称"],
        "fields": fields,
        "field_sources": field_sources,
        "field_variants": field_variants,
        "disease_atlases": disease_atlases,
        "epidemiology": epidemiology,
        "code_match": code_match,
        "sources": [
            {
                "id": source["id"],
                "title": source["title"],
                "url": source["url"],
                "kind": source["kind"],
                "site_name": source.get("site_name") or "",
                "date": source.get("date") or "",
                "content_hash": source.get("content_hash") or "",
                "chars": len(source["text"]),
                "used": source["id"] in used_ids,
            }
            for source in sources
        ],
        "warnings": warnings,
        "filled_count": filled_count,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "completeness_audit": completeness_audit,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "model": getattr(result, "model", ""),
    }
