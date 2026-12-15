"""百度百科药品信息抓取（wapbaike）。

为什么只能走 wapbaike：PC 域 `baike.baidu.com/item/...` 无论带不带 subLemmaId 都返回
403「百度安全验证」；`wapbaike.baidu.com` 正常 200 且内容更全。

页面结构（实测，Next.js SSR）：
  - <meta name="description"> 摘要：最完整的字段（厂家、原研参照、获批日期、适应症）
  - div[data-tag="paragraph"] 正文：批准文号 / MAH 常在里面
  - 部分模板没有 data-tag 段落 → 回落到整页 get_text()

只需要「中国获批时间」，不要把海外上市（2003 德国 / 2008 FDA）或「新适应症获批」当首次上市。
"""
from __future__ import annotations

import logging
import re
from datetime import date

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

WAP_URL = "https://wapbaike.baidu.com/item/{kw}"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 只认「中国首次获批/进口」的表述；月、日可选
CHINA_DATE_PATTERNS = [
    r"((?:19|20)\d{2})\s*年\s*(\d{1,2})?\s*月?\s*(\d{1,2})?\s*日?[^。；\n]{0,12}?"
    r"首次获得(?:中国)?国家药品监督管理局(?:上市)?批准",
    # 「于2020年10月9日获国家药品监督管理局批准上市」——不带"首次"的写法很常见
    r"((?:19|20)\d{2})\s*年\s*(\d{1,2})?\s*月?\s*(\d{1,2})?\s*日?[^。；\n]{0,10}?"
    r"获(?:中国)?(?:国家药品监督管理局|国家药监局|NMPA|中国国家药监局)(?:批准)?上市",
    r"((?:19|20)\d{2})\s*年\s*(\d{1,2})?\s*月?\s*(\d{1,2})?\s*日?[^。；\n]{0,12}?"
    r"获中国(?:国家)?(?:药监局|药品监督管理局|NMPA)(?:上市)?批准",
    r"((?:19|20)\d{2})\s*年\s*(\d{1,2})?\s*月?\s*(\d{1,2})?\s*日?[^。；\n]{0,12}?"
    r"首次获准进口中国",
    r"((?:19|20)\d{2})\s*年\s*(\d{1,2})?\s*月?\s*(\d{1,2})?\s*日?[^。；\n]{0,12}?"
    r"在中国(?:获批|批准上市|上市)",
]
BAD_NEAR = ("新适应症", "新增适应症", "新适应证", "扩展适应症")

APPROVAL_RE = re.compile(r"国药准字[A-Za-z]?\d+")
MFR_RE = re.compile(
    r"(?:药品上市许可持有人及生产厂家|药品上市许可持有人|生产厂家|生产企业|上市许可持有人)"
    r"[为是：:\s]*([\u4e00-\u9fff（）()A-Za-z·．\.]{4,40}?(?:公司|集团|厂))"
)
MFR_FROM_SUMMARY_RE = re.compile(
    r"([\u4e00-\u9fff（）()A-Za-z·．\.]{4,40}?(?:公司|集团))(?=开发|生产|申报|研发)"
)
BRAND_FROM_SUMMARY_RE = re.compile(r"商品名(?:称)?\s*[为是：:]\s*([\u4e00-\u9fffA-Za-z®]{2,12})")
# 「用于治疗弥漫性大B细胞淋巴瘤、滤泡性淋巴瘤及慢性淋巴细胞性白血病」这种没有"适应症"前缀的写法
USED_FOR_RE = re.compile(r"(?:用于治疗|用于)([^。；\n]{6,200})")
USED_FOR_SPLIT_RE = re.compile(r"[、，,]|及|和|以及")
REF_BRAND_RE = re.compile(r"原研药\s*([\u4e00-\u9fff]{2,8})\s*[®]")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
ASCII_ONLY_RE = re.compile(r"^[A-Za-z0-9\s\.\-®]+$")
GENERIC_TAIL_RE = re.compile(r"(注射液|注射剂|片|胶囊|颗粒|散|丸|软膏|乳膏|滴眼液|口服液|糖浆|栓)$")
TODAY = date.today()


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _norm_date(y: str, m: str | None, d: str | None) -> str:
    try:
        yi, mi = int(y), int(m) if m else 1
        di = int(d) if d else 1
    except (TypeError, ValueError):
        return ""
    if not (1900 <= yi <= TODAY.year):
        return ""
    if not (1 <= mi <= 12 and 1 <= di <= 31):
        return ""
    return f"{yi:04d}-{mi:02d}-{di:02d}"


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"[。；\n]", text) if s.strip()]


def _extract_china_date(text: str, kw: str) -> str:
    """只认「中国首次获批/进口」，且同一句里主语必须是这个药（防把别的药的获批日期抓来）。"""
    candidates = []
    for sentence in _sentences(text):
        if not any(tag in sentence for tag in (kw, "本品", "该药", "该产品", "公司")):
            continue
        for pat in CHINA_DATE_PATTERNS:
            for m in re.finditer(pat, sentence):
                prefix = sentence[: m.start()]
                # 药名必须出现在日期之前：否则会抓到「2026年5月，艾可瑞妥单抗…获批联合利妥昔单抗」这种别人的获批
                if not any(tag in prefix for tag in (kw, "本品", "该药", "该产品")):
                    continue
                # 「新增适应症」只排除紧邻该日期的，不能把整句都否掉（同一句里常有"并于…新增适应症纳入"）
                window = sentence[max(0, m.start() - 18): m.end() + 18]
                if any(bad in window for bad in BAD_NEAR):
                    continue
                value = _norm_date(m.group(1), m.group(2), m.group(3))
                if value:
                    candidates.append(value)
    return min(candidates) if candidates else ""


def _page_text(soup: BeautifulSoup) -> str:
    """整页文本。不同词条模板差异很大（有的正文在 data-tag=paragraph，有的不在），
    统一取整页纯文本最稳；脚本样式先删掉。"""
    clone = BeautifulSoup(str(soup), "html.parser")
    for tag in clone(["script", "style"]):
        tag.decompose()
    return _clean(clone.get_text(" ", strip=True))


def _looks_like_drug(text: str) -> bool:
    signals = ("注射液", "片", "胶囊", "颗粒", "适应症", "批准文号", "国药准字",
               "生物类似药", "单抗", "医保", "剂型", "规格")
    return sum(1 for s in signals if s in text) >= 3


def _split_sentences(text: str) -> list[str]:
    """按句号切，但不切括号里的（适应症里大量「（国际工作分类B、C 和D 亚型）」）。"""
    parts, buf, depth = [], [], 0
    for ch in str(text or ""):
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        if ch == "。" and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


INDICATION_START_RE = re.compile(r"适应症[为是：:]\s*(.+)")
INDICATION_PREFIX_RE = re.compile(r"^(?:本品|本药)?\s*(?:适用于|用于|用于治疗)?\s*[：:]?\s*")


def _extract_indications(summary: str, body: str) -> list[str]:
    """从百科摘要里抽适应症句子（摘要通常就是说明书适应症原文）。"""
    for source in (summary, body):
        if not source:
            continue
        m = INDICATION_START_RE.search(source)
        if not m:
            continue
        out = []
        for sentence in _split_sentences(m.group(1)):
            cleaned = INDICATION_PREFIX_RE.sub("", sentence).strip(" 。；;")
            if 8 <= len(cleaned) <= 200:
                out.append(cleaned)
        if out:
            return out[:8]
    # 没有「适应症为」的写法：退一步抓「用于治疗 A、B 及 C」
    for source in (summary, body):
        if not source:
            continue
        m = USED_FOR_RE.search(source)
        if m:
            pieces = [p.strip() for p in USED_FOR_SPLIT_RE.split(m.group(1))]
            pieces = [p for p in pieces if 4 <= len(p) <= 60 and not any(x in p for x in ("医保", "目录", "纳入"))]
            if pieces:
                return pieces[:8]
    return []


def fetch_drug(name: str, timeout: int = 15) -> dict | None:
    """查百科。命中返回结构化 dict；未命中或非药品条目返回 None。"""
    kw = _clean(name)
    if not kw or len(kw) < 2:
        return None

    url = WAP_URL.format(kw=requests.utils.quote(kw))
    try:
        resp = requests.get(url, headers=HEADERS, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[百科] 请求失败 %s: %s", kw, exc)
        return None
    if resp.status_code != 200:
        logger.info("[百科] %s HTTP %s（视为未命中）", kw, resp.status_code)
        return None

    soup = BeautifulSoup(resp.text, "html.parser")
    page_title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""
    page_title = re.sub(r"[_\-]百度百科.*$", "", page_title).strip()
    page_title = re.sub(r"（[^（）]*）$", "", page_title).strip()

    desc_tag = soup.find("meta", attrs={"name": "description"})
    meta_desc = _clean(desc_tag.get("content", "")) if desc_tag else ""
    body = _page_text(soup)
    full_text = "\n".join(x for x in (meta_desc, body) if x)

    # 百科常把商品名重定向到通用名条目（查「茁乐」→「注射用奥马珠单抗」），
    # 所以只要查询词出现在标题/摘要/正文开头，就认这个条目。
    haystack = f"{page_title}\n{meta_desc}\n{full_text[:800]}"
    if kw not in haystack:
        logger.info("[百科] %s 与页面不匹配（title=%s）", kw, page_title[:30])
        return None
    if not _looks_like_drug(full_text):
        logger.info("[百科] %s 不是药品条目", kw)
        return None

    manufacturer = ""
    m = MFR_RE.search(full_text) or MFR_FROM_SUMMARY_RE.search(full_text)
    if m:
        candidate = _clean(m.group(1))
        # 防把正文档子里的碎句当厂家名
        if len(candidate) <= 30 and not any(x in candidate for x in ("年", "的", "由", "在", "、", "，")):
            manufacturer = candidate

    m = APPROVAL_RE.search(full_text)
    approval_number = m.group(0) if m else ""

    brand = ""
    m = BRAND_FROM_SUMMARY_RE.search(full_text)
    if m:
        brand = _clean(m.group(1)).rstrip("®").strip()
    elif page_title == kw and not GENERIC_TAIL_RE.search(page_title):
        brand = kw  # 用商标名查的，条目名本身就是品牌

    if brand and (ASCII_ONLY_RE.match(brand) or not CJK_RE.search(brand)):
        brand = ""  # 只收中文商品名

    m = REF_BRAND_RE.search(full_text)
    reference_brand = _clean(m.group(1)).rstrip("®").strip() if m else ""

    category = ""
    # 只有「主商品种是该药的类似药」才算，避免通用名条目里提到别的类似药被误判
    if re.search(re.escape(kw) + r"[^。]{0,25}(?:是|为)[^。]{0,25}生物类似药", full_text):
        category = "生物类似药"
    elif reference_brand:
        category = "原研"

    m = re.search(r"规格[为是：:\s]*([^。；\n]{2,40})", full_text)
    spec = _clean(m.group(1))[:100] if m else ""

    info = {
        "query": kw,
        "title": page_title,
        "brand_cn": brand,
        "manufacturer": manufacturer,
        "approval_number": approval_number,
        "spec": spec,
        "category": category,
        "reference_brand": reference_brand,
        "china_approval_date": _extract_china_date(full_text, kw),
        "indications": _extract_indications(meta_desc, full_text),
        "summary": meta_desc[:500],
        "source_url": url,
    }
    logger.info("[百科] %s → 品牌=%s 厂家=%s 批准文号=%s 国内获批=%s 类型=%s",
                kw, brand or "-", manufacturer or "-", approval_number or "-",
                info["china_approval_date"] or "-", category or "-")
    return info
