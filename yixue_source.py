"""医学百科（www.yixue.com）药品词条抓取。

网站是 MediaWiki，页面服务端渲染，不需要浏览器。常见药品词条分两种：
  - 通用名页（如「聚乙二醇干扰素α-2a」）：有「适应症」「用法用量」等完整章节；
  - 商品名页通常重定向到通用名页；剂型全名页可能只有不良反应/禁忌等。
优先用商品名/去剂型通用名找通用名页，再读适应症和用法用量。
"""
from __future__ import annotations

import logging
import re
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_URL = "https://www.yixue.com/"
API_URL = "https://www.yixue.com/api.php"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

_FORM_PREFIXES = ("注射用", "吸入用", "外用", "口服", "复方", "精制")
_FORM_SUFFIXES = (
    "注射液", "注射剂", "缓释片", "控释片", "分散片", "咀嚼片", "薄膜衣片", "片", "胶囊",
    "颗粒", "散", "丸", "乳膏", "凝胶", "滴眼液", "滴耳液", "栓", "糖浆", "口服溶液",
    "口服液", "混悬液", "喷雾剂", "气雾剂", "贴剂",
)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _core_name(name: str) -> str:
    """去掉剂型前后缀：聚乙二醇干扰素α-2a注射液 → 聚乙二醇干扰素α-2a。"""
    text = re.sub(r"\s", "", str(name or ""))
    for prefix in _FORM_PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix) + 1:
            text = text[len(prefix):]
            break
    for suffix in sorted(_FORM_SUFFIXES, key=len, reverse=True):
        if text.endswith(suffix) and len(text) > len(suffix) + 1:
            text = text[:-len(suffix)]
            break
    return text


def _candidate_names(name: str, brand: str = "") -> list[str]:
    candidates: list[str] = []
    for value in (brand, name, _core_name(name)):
        value = _clean(value).replace("®", "").replace("™", "")
        if value and len(value) >= 2 and value not in candidates:
            candidates.append(value)
    return candidates


def _get(url: str, timeout: int = 15) -> tuple[str, str]:
    try:
        response = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True)
        response.encoding = response.apparent_encoding or "utf-8"
        if response.status_code == 200:
            return response.text, str(response.url)
    except Exception as exc:  # noqa: BLE001
        logger.warning("📚 [医学百科] 请求失败 %s: %s", url, exc)
    return "", ""


def _search_titles(keyword: str, limit: int = 5) -> list[str]:
    try:
        response = requests.get(
            API_URL,
            params={"action": "query", "list": "search", "srsearch": keyword,
                    "format": "json", "srlimit": limit},
            headers=HEADERS,
            timeout=15,
        )
        if response.status_code != 200:
            return []
        payload = response.json()
        return [
            str(item.get("title") or "").strip()
            for item in (payload.get("query", {}).get("search") or [])
            if item.get("title")
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("📚 [医学百科] 搜索失败 %s: %s", keyword, exc)
        return []


def _sections(content) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for heading in content.find_all(["h2", "h3"]):
        name = _clean(heading.get_text(" ", strip=True))
        if not name:
            continue
        level = int(heading.name[1])
        parts: list[str] = []
        for sibling in heading.find_next_siblings():
            if sibling.name in ("h1", "h2", "h3") and (
                sibling.name == "h1" or int(sibling.name[1]) <= level
            ):
                break
            text = _clean(sibling.get_text(" ", strip=True))
            if text:
                parts.append(text)
        out.append((name, "\n".join(parts)))
    return out


def _extract_indications(section_text: str) -> list[str]:
    names: list[str] = []
    for line in str(section_text or "").splitlines():
        line = _clean(line)
        if not line:
            continue
        line = re.sub(r"^\s*(?:[（(]?\d+[)）.、．:：]|[①②③④⑤⑥⑦⑧⑨⑩])\s*", "", line)
        match = re.match(r"^([^：:]{2,30}?)\s*[：:]", line)
        if not match:
            continue
        name = _clean(match.group(1))
        name = re.sub(r"^(?:本品|本药|该药|适用于|用于|用于治疗)\s*", "", name)
        if not (2 <= len(name) <= 20):
            continue
        if any(word in name for word in ("本品", "用于", "适用", "治疗", "患者", "剂量", "注意")):
            continue
        if name not in names:
            names.append(name)
    return names


def _extract_brand(text: str) -> str:
    match = re.search(r"商品名(?:称)?\s*(?:为|是|：|:)?\s*([\u4e00-\u9fa5A-Za-z0-9®]{2,20})",
                      str(text or ""))
    return _clean(match.group(1)).rstrip("®").strip() if match else ""


def _parse_page(html: str, query: str) -> dict | None:
    soup = BeautifulSoup(html or "", "html.parser")
    content = soup.select_one(".mw-parser-output") or soup.select_one("#mw-content-text") or soup
    for tag in content.select("script, style, .navbox, .toc, .mw-editsection, "
                              "sup.reference, .reference, .noprint"):
        tag.decompose()
    page_title = ""
    heading = content.find("h1") or soup.find("h1")
    if heading:
        page_title = _clean(heading.get_text(" ", strip=True))
    elif soup.title:
        page_title = re.sub(r"\s*[-_]医学百科.*$", "", _clean(soup.title.get_text(" ", strip=True)))
    text_all = _clean(content.get_text(" ", strip=True))
    if not text_all:
        return None
    # 防串页：查询词至少要在标题或正文开头出现
    haystack = f"{page_title}\n{text_all[:4000]}"
    if query and query not in haystack and _core_name(query) not in haystack:
        return None
    if "适应症" not in text_all and "用法用量" not in text_all:
        return None

    sections = _sections(content)
    indications_text = ""
    usage = ""
    contraindication = ""
    for name, body in sections:
        if not indications_text and (name == "适应症" or name.endswith("适应症")):
            indications_text = body
        if not usage and "用法用量" in name:
            usage = body
        if not contraindication and "禁忌" in name:
            contraindication = body
    indications = _extract_indications(indications_text)
    approval_match = re.search(r"国药准字[A-Za-z]?\d+", text_all)
    return {
        "query": query,
        "title": page_title,
        "url": "",
        "brand_cn": _extract_brand(text_all),
        "approval_number": approval_match.group(0) if approval_match else "",
        "indications": indications,
        "usage": usage,
        "contraindication": contraindication,
    }


def fetch_drug(name: str, brand: str = "", timeout: int = 15) -> dict | None:
    """按商品名/通用名查医学百科；命中返回结构化 dict，未命中返回 None。"""
    candidates = _candidate_names(name, brand)
    if not candidates:
        return None
    fallback: dict | None = None
    for candidate in candidates:
        html, final_url = _get(BASE_URL + quote(candidate), timeout=timeout)
        if not html:
            continue
        data = _parse_page(html, candidate)
        if not data:
            continue
        data["url"] = final_url
        data["source_url"] = final_url
        if data.get("indications"):
            logger.info("📚 [医学百科] %s → %s / 适应症 %d 条",
                        candidate, data.get("title") or "", len(data["indications"]))
            return data
        if fallback is None:
            fallback = data

    # 直接标题没找到时，用站内搜索接口取前几个候选标题
    for keyword in candidates[:2]:
        for title in _search_titles(keyword):
            html, final_url = _get(BASE_URL + quote(title), timeout=timeout)
            if not html:
                continue
            data = _parse_page(html, title)
            if not data:
                continue
            data["url"] = final_url
            data["source_url"] = final_url
            if data.get("indications"):
                logger.info("📚 [医学百科] %s → %s / 适应症 %d 条",
                            keyword, data.get("title") or "", len(data["indications"]))
                return data
            if fallback is None:
                fallback = data
    if fallback:
        logger.info("📚 [医学百科] %s → %s （仅用法用量，无适应症）",
                    name, fallback.get("title") or "")
    return fallback
