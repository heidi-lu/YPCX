"""39药品通（ypk.39.net）：按药名/商品名抓说明书页的适应症、用法用量、厂家、批准文号。

站内搜索页是 JS 渲染的，直接 requests 拿不到结果；这里用 deepseek_search 先定位
`https://ypk.39.net/<drugid>/` 详情页，再用 requests 抓正文（详情页是服务端渲染的）。

用法：
    python ypk39_source.py 安道生
"""
from __future__ import annotations

import logging
import re

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")}
DETAIL_URL = "https://ypk.39.net/{drug_id}/"
MANUAL_URL = "https://ypk.39.net/{drug_id}/manual"

_LABELS = ("【适应症】", "【功能主治】", "【用法用量】", "【批准文号】", "【生产企业】",
           "【主要成份】", "【不良反应】", "【禁忌】",
           "适应症", "功能主治", "用法用量", "批准文号", "生产企业", "主要成份")
_STOP_LABELS = set(_LABELS) | {"【药品名称】", "【成份】", "【性状】", "【规格】", "【包装】", "【贮藏】",
                                "【有效期】", "【执行标准】", "【批准文号】", "【生产企业】","药品名称", "商品名称", "注意事项", "药物相互作用", "规格", "剂型",
                                "相关标签", "概述", "详细说明书", "权威问答", "相关文章"}


def _get(url: str, timeout: int = 20) -> str:
    try:
        resp = requests.get(url, headers=UA, timeout=timeout)
        resp.encoding = resp.apparent_encoding
        return resp.text if resp.status_code == 200 else ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("💊 [39药品通] 请求失败 %s: %s", url, exc)
        return ""


def _find_drug_ids(name: str) -> list[str]:
    """用搜索引擎定位 39药品通 的药页 id（站内搜索是 JS，抓不了），返回多个候选。"""
    from deepseek_search import search as ds_search

    ids: list[str] = []
    for query in (f"site:ypk.39.net {name}", f"{name} 39药品通 说明书"):
        for hit in ds_search(query, 6) or []:
            url = str(hit.get("url") or "")
            match = re.search(r"ypk\.39\.net/(\d{5,})/", url)
            if match and match.group(1) not in ids:
                ids.append(match.group(1))
    return ids[:4]


def _section(lines: list[str], label: str) -> str:
    """取「标签：」后面到下一个标签之前的正文。"""
    for i, line in enumerate(lines):
        if not line.startswith(label):
            continue
        parts = [re.sub(rf"^{label}[：:]?", "", line).strip()]
        for nxt in lines[i + 1:]:
            if any(nxt.startswith(x) for x in _STOP_LABELS):
                break
            parts.append(nxt)
            if sum(len(p) for p in parts) > 600:
                break
        text = "".join(p for p in parts if p)
        return text.strip("：: ")
    return ""


def fetch(name: str) -> dict | None:
    """抓一个药在 39药品通 的说明书信息；找不到返回 None。"""
    key = re.sub(r"\\s", "", str(name or ""))
    for drug_id in _find_drug_ids(name):
        data = _parse(drug_id, key)
        if data:
            return data
    logger.info("💊 [39药品通] 没找到名字对得上的药页: %s", name)
    return None


def _parse(drug_id: str, key: str) -> dict | None:
    html = _get(DETAIL_URL.format(drug_id=drug_id))
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""
    # 同名不同厂很多（安道生 vs 德士古），标题里必须有药名才算
    if key and key not in re.sub(r"\\s", "", title):
        return None
    lines = [x.strip() for x in re.sub(r"[ \t\u3000]+", " ", soup.get_text("\n")).splitlines() if x.strip()]
    data = {
        "url": DETAIL_URL.format(drug_id=drug_id),
        "manual_url": MANUAL_URL.format(drug_id=drug_id),
        "title": title,
        "indications": _section(lines, "适应症") or _section(lines, "功能主治"),
        "usage": _section(lines, "用法用量"),
        "approval_no": _section(lines, "批准文号"),
        "manufacturer": _section(lines, "生产企业"),
        "ingredient": _section(lines, "主要成份"),
    }
    # 详情页的适应症/用法用量是截断的（结尾「...」），说明书页才是全文
    manual_html = _get(data["manual_url"])
    if manual_html:
        manual_soup = BeautifulSoup(manual_html, "html.parser")
        manual_lines = [x.strip() for x in re.sub(r"[ \t\u3000]+", " ",
                        manual_soup.get_text("\n")).splitlines() if x.strip()]
        full_ind = _section(manual_lines, "【适应症】") or _section(manual_lines, "适应症")
        full_usage = _section(manual_lines, "【用法用量】") or _section(manual_lines, "用法用量")
        if full_ind and len(full_ind) > len(data["indications"]):
            data["indications"] = full_ind
        if full_usage and len(full_usage) > len(data["usage"]):
            data["usage"] = full_usage
    if not (data["indications"] or data["manufacturer"]):
        return None
    logger.info("💊 [39药品通] %s → %s", key, title[:40] or data["url"])
    return data


def main() -> None:
    import json
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(json.dumps(fetch(sys.argv[1] if len(sys.argv) > 1 else "安道生"),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
