"""用真浏览器（Edge + CDP）走搜索引擎拿结果链接。

为什么不用搜索 API：实测 DeepSeek 搜索对中文药企官网 PDF 覆盖很差
（「马来酸奈拉替尼片 说明书 pdf」搜不到复宏汉霖那份），但同样的词在
Bing 网页版里第一条就是。搜索引擎的反爬也认真浏览器，所以复用 cde_source 那套。
"""
from __future__ import annotations

import base64
import json
import logging
import re
import time
import urllib.parse

import cde_source as C

logger = logging.getLogger(__name__)

BING_SEARCH = "https://cn.bing.com/search?q={query}&count=20"
_BING_CK_RE = re.compile(r"[?&]u=a1([A-Za-z0-9_\-]+)")
_CACHE: dict[str, list[str]] = {}


def _decode_bing_link(url: str) -> str:
    """Bing 把部分结果包成 bing.com/ck/a?...&u=a1<base64>，这里解回真实地址。"""
    text = str(url or "")
    match = _BING_CK_RE.search(text)
    if not match:
        return text
    token = match.group(1)
    token += "=" * (-len(token) % 4)
    try:
        return base64.urlsafe_b64decode(token).decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return text


@C.with_browser_lock
def search_results(query: str, limit: int = 12) -> list[dict]:
    """浏览器里搜一次，返回 [{"url","title"}]（已解开 Bing 跳转包装）。"""
    text = " ".join(str(query or "").split())  # 多空格会让 Bing 退化成「马来→马来西亚」这种模糊结果
    if not text:
        return []
    if text in _CACHE:
        return _CACHE[text]
    browser = C._get_browser()
    if browser is None:
        return []
    url = BING_SEARCH.format(query=urllib.parse.quote(text))
    try:
        browser.call("Page.navigate", url=url)
        # 等「新一页」真的加载好：只等 #b_results 有节点不够——上一页的 DOM 还在，
        # 会读到上一次搜索的结果（实测串成「马来西亚」）。所以要求 URL 里带本次查询词。
        deadline = time.time() + 20
        while time.time() < deadline:
            time.sleep(1)
            state = browser.js("document.readyState")
            href = str(browser.js("location.href") or "")
            decoded = urllib.parse.unquote(href).replace("+", " ")
            count = browser.js("document.querySelectorAll('#b_results li h2 a').length") or 0
            if state == "complete" and text in decoded and isinstance(count, int) and count > 0:
                break
        raw = browser.js(
            """JSON.stringify([...document.querySelectorAll('#b_results li h2 a')]
                .map(a=>({url:a.href, title:(a.innerText||'').trim()})).filter(x=>x.url))"""
        )
        items = json.loads(raw or "[]")
    except Exception as exc:  # noqa: BLE001
        logger.warning("🔎 [浏览器搜索] 失败 %s: %s", text, exc)
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in items:
        real = _decode_bing_link(item.get("url") or "")
        if not real or real in seen or "bing.com" in real:
            continue
        seen.add(real)
        out.append({"url": real, "title": str(item.get("title") or "").strip()})
        if len(out) >= limit:
            break
    logger.info("🔎 [浏览器搜索] %s → %d 条", text, len(out))
    _CACHE[text] = out
    return out


def search_links(query: str, limit: int = 12) -> list[str]:
    """只要链接的旧接口。"""
    return [item["url"] for item in search_results(query, limit)]
