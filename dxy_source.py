"""用药助手登录（持久化会话）+ 说明书抓取。"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

import cde_source as C
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

logger = logging.getLogger(__name__)

COOKIE_FILE = os.path.join(BASE_DIR, ".dxy_cookies.json")
HOME = "https://drugs.dxy.cn/pc"
UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")}
SECTIONS = ("适应症", "用法用量", "禁忌", "注意事项", "不良反应", "特殊人群", "药物相互作用",
            "孕妇及哺乳期妇女用药", "儿童用药", "老年用药", "药物过量", "药理毒理", "药代动力学")


def _section(lines: list[str], label: str) -> str:
    for index, line in enumerate(lines):
        if line.strip() != label:
            continue
        parts: list[str] = []
        for nxt in lines[index + 1:]:
            text = nxt.strip()
            if text in SECTIONS or text in ("登录", "展开", "收起"):
                break
            parts.append(text)
            if sum(len(p) for p in parts) > 3000:
                break
        return "\n".join(re.sub(r"\s+", "", part) for part in parts if str(part).strip())
    return ""


def _drop_login_wall(text: str) -> str:
    """未登录时正文会以「...登录」截断，这种不算说明书内容。"""
    value = str(text or "").strip()
    if re.search(r"(?:登录|展开)\s*$", value):
        return ""
    return value


@C.with_browser_lock
def login(user: str = "", password: str = "", wait_captcha: int = 120) -> bool:
    """用账号密码登录一次；成功后把 Cookie 存到 .dxy_cookies.json。"""
    user = user or os.getenv("DXY_USER", "").strip()
    password = password or os.getenv("DXY_PASS", "").strip()
    if not user or not password:
        logger.warning("💊 [用药助手] 缺少 DXY_USER / DXY_PASS")
        return False
    browser = C._get_browser()
    if browser is None:
        return False
    try:
        browser.call("Page.navigate", url=HOME)
        time.sleep(8)
        browser.js(
            """(function(){var a=[...document.querySelectorAll('a,span,div,button')]
                .find(x=>(x.innerText||'').trim()==='登录' && x.children.length===0);
                if(a) a.click();})()"""
        )
        time.sleep(3)
        # 切「密码登录」
        browser.js(
            """(function(){var t=[...document.querySelectorAll('a,span,div,li,button')]
                .find(x=>(x.innerText||'').trim()==='密码登录');
                if(t) t.click();})()"""
        )
        time.sleep(1)
        filled = browser.js(
            """(function(){
                var u=document.querySelector('input[name=username]');
                var p=document.querySelector('input[name=password]');
                if(!u||!p) return 'no-input';
                u.value=%s; u.dispatchEvent(new Event('input',{bubbles:true}));
                p.value=%s; p.dispatchEvent(new Event('input',{bubbles:true}));
                var cb=document.querySelector('input[type=checkbox]');
                if(cb && !cb.checked) cb.click();
                return 'ok';
            })()""" % (json.dumps(user), json.dumps(password))
        )
        if filled != "ok":
            logger.warning("💊 [用药助手] 找不到登录输入框")
            return False
        time.sleep(1)
        browser.js(
            """(function(){var b=[...document.querySelectorAll('button,div[role=button]')]
                .find(x=>(x.innerText||'').trim()==='登录');
                if(b) b.click();})()"""
        )
        # 等登录成功（出现验证码就让调用方自己处理）
        for _ in range(max(1, wait_captcha // 5)):
            time.sleep(5)
            status = browser.js(
                """(function(){
                    var txt=document.body.innerText||'';
                    if(/滑动|拖动|验证/.test(txt)) return 'captcha';
                    return txt.includes('登录') ? 'pending' : 'ok';
                })()"""
            )
            if status == "ok":
                break
        cookies = browser.call("Network.getAllCookies") or {}
        jar = cookies.get("result", {}).get("cookies") or []
        keep = [c for c in jar if "dxy.cn" in str(c.get("domain", ""))]
        with open(COOKIE_FILE, "w", encoding="utf-8") as handle:
            json.dump(keep, handle, ensure_ascii=False)
        logger.info("💊 [用药助手] 登录完成，保存 %d 个 cookie", len(keep))
        return bool(keep)
    finally:
        C.close()


def _session() -> requests.Session:
    session = requests.Session()
    session.headers.update(UA)
    if os.path.exists(COOKIE_FILE):
        try:
            for cookie in json.load(open(COOKIE_FILE, encoding="utf-8")):
                session.cookies.set(cookie["name"], cookie["value"], domain=cookie.get("domain"))
        except Exception:  # noqa: BLE001
            pass
    return session


def _parse_search_item(item: dict) -> dict:
    """解析丁香搜索结果卡片：名称（商品名）+ 规格 + 厂商。"""
    text = str(item.get("text") or "")
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    first = lines[0] if lines else ""
    generic_name, brand_name, spec = first, "", ""
    m = re.match(r"^(.*?)[（(]([^）)]+)[）)]\s*(.*)$", first)
    if m:
        generic_name = m.group(1).strip()
        brand_name = m.group(2).strip()
        spec = m.group(3).strip()
    m_mfr = re.search(r"厂商[：:]\s*(.+?)(?:\s+成分[：:]|\n|$)", text)
    manufacturer = m_mfr.group(1).strip() if m_mfr else ""
    href = str(item.get("href") or "")
    url = href if href.startswith("http") else "https://drugs.dxy.cn" + href if href else ""
    return {
        "url": url,
        "title": first,
        "generic_name": generic_name,
        "brand_name": brand_name,
        "specification": spec,
        "manufacturer": manufacturer,
    }


def _parse_search_html(html: str, limit: int = 12) -> list[dict]:
    """解析丁香搜索结果页（SSR 页面，requests 可直接拿到结果）。"""
    soup = BeautifulSoup(html or "", "html.parser")
    results: list[dict] = []
    seen: set[str] = set()
    for anchor in soup.select('a[href*="/pc/drug/"]'):
        href = str(anchor.get("href") or "")
        if not href or href in seen:
            continue
        seen.add(href)
        parsed = _parse_search_item({
            "href": href,
            "text": anchor.get_text("\n", strip=True),
        })
        if not parsed["url"]:
            continue
        results.append(parsed)
        if len(results) >= limit:
            break
    return results


@C.with_browser_lock
def search_candidates(name: str, manufacturer: str = "", limit: int = 12) -> list[dict]:
    """按药名搜丁香列表，返回全部可解析的搜索结果（不只第一条）。"""
    keyword = str(name or "").strip()
    if not keyword:
        return []
    try:
        response = _session().get(
            f"https://drugs.dxy.cn/pc/search?keyword={quote(keyword)}", timeout=15)
        if response.status_code == 200:
            results = _parse_search_html(response.text, limit)
            if results:
                if manufacturer:
                    results.sort(key=lambda x: 0 if _same_company(x.get("manufacturer", ""), manufacturer) else 1)
                return results
    except Exception as exc:  # noqa: BLE001
        logger.warning("💊 [用药助手] 请求搜索失败 %s: %s", keyword, exc)
    browser = C._get_browser()
    if browser is None:
        return []
    browser.call("Page.navigate",
                 url=f"https://drugs.dxy.cn/pc/search?keyword={quote(keyword)}")
    # 搜索结果要等它渲染完（实测 10 秒左右才出卡片）
    time.sleep(10)
    raw_items = "[]"
    for _ in range(6):
        raw_items = browser.js(
            """JSON.stringify([...document.querySelectorAll('a[href*="/pc/drug/"]')]
                .map(a=>({href:a.getAttribute('href'), text:(a.innerText||'').trim()})))"""
        ) or "[]"
        if raw_items not in ("[]", ""):
            break
        time.sleep(3)
    try:
        items = json.loads(raw_items)
    except Exception:  # noqa: BLE001
        items = []
    results: list[dict] = []
    seen: set[str] = set()
    for item in items:
        parsed = _parse_search_item(item)
        if not parsed["url"] or parsed["url"] in seen:
            continue
        seen.add(parsed["url"])
        results.append(parsed)
        if len(results) >= limit:
            break
    if manufacturer:
        results.sort(key=lambda x: 0 if _same_company(x.get("manufacturer", ""), manufacturer) else 1)
    if not results:
        logger.info("💊 [用药助手] 搜不到 %s", keyword)
    return results


def _norm_brand(value: str) -> str:
    return re.sub(r"[®™\s（）()·]", "", str(value or "")).lower()


def _same_brand(left: str, right: str) -> bool:
    a, b = _norm_brand(left), _norm_brand(right)
    return bool(a and b and (a == b or a in b or b in a))


def _label_data_from_lines(lines: list[str], target: str, title: str = "") -> dict | None:
    data = {
        "url": target, "title": title,
        "indications": _section(lines, "适应症"),
        "usage": _section(lines, "用法用量"),
        "contraindication": _section(lines, "禁忌"),
    }
    for key in ("indications", "usage", "contraindication"):
        data[key] = _drop_login_wall(data[key])
    if not data["indications"] and not data["usage"]:
        return None
    return data


@C.with_browser_lock
def search(name: str, manufacturer: str = "", brand: str = "",
           strict: bool = False) -> dict | None:
    """按药名搜说明书，返回 {"url", "title", "manufacturer"}。

    搜索结果里同一个通用名会有多家的产品（安道生 / 护贞 / 恒瑞…），
    优先挑「厂商」和本行厂家对得上的那条。
    """
    results = search_candidates(name, manufacturer)
    if not results:
        return None
    if brand:
        for item in results:
            cand_brand = str(item.get("brand_name") or "")
            title = str(item.get("title") or "")
            if (cand_brand and _same_brand(brand, cand_brand)) or (brand in title):
                return item
    if manufacturer:
        for item in results:
            if _same_company(item["manufacturer"], manufacturer):
                return item
    if strict:
        return None
    return results[0]


def _same_company(a: str, b: str) -> bool:
    """厂家是否是同一家（Baxter Oncology GmbH vs Baxter Deutschland GmbH 算同一家）。"""

    def key(text: str) -> str:
        value = re.sub(r"[\s，,。.（）()]", "", str(text or "")).lower()
        return re.sub(r"(股份有限公司|有限责任公司|有限公司|集团|公司|制药|药业|医药|gmbh|ltd|co|inc|corp|ag|plc)",
                      "", value)

    ka, kb = key(a), key(b)
    if not ka or not kb:
        return False
    if ka == kb or ka in kb or kb in ka:
        return True
    head_a = ka.split()[0] if " " in ka else ka
    head_b = kb.split()[0] if " " in kb else kb
    return len(head_a) >= 4 and head_a == head_b


@C.with_browser_lock
def fetch(url: str) -> dict | None:
    """抓一个药页的说明书。

    登录态在浏览器的 localStorage 里（不在 cookie），所以只能让浏览器渲染后再读文本。
    """
    target = str(url or "").strip()
    if not target:
        return None
    try:
        response = _session().get(target, timeout=20)
        if response.status_code == 200:
            soup = BeautifulSoup(response.text, "html.parser")
            for tag in soup(["script", "style", "nav", "header", "footer"]):
                tag.decompose()
            lines = [line.strip() for line in soup.get_text("\n", strip=True).splitlines() if line.strip()]
            title = str(soup.title.get_text(" ", strip=True)) if soup.title else ""
            data = _label_data_from_lines(lines, target, title)
            if data:
                return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("💊 [用药助手] 请求说明书失败 %s: %s", target, exc)
    browser = C._get_browser()
    if browser is None:
        logger.warning("💊 [用药助手] 浏览器不可用")
        return None
    browser.call("Page.navigate", url=target)
    time.sleep(9)
    title = str(browser.js("document.title") or "").strip()
    body = str(browser.js("document.body.innerText") or "")
    lines = [x.strip() for x in body.splitlines() if x.strip()]
    return _label_data_from_lines(lines, target, title)


@C.with_browser_lock
def login_manual(wait_seconds: int = 300) -> bool:
    """弹出**可见**的浏览器，人工登录一次（密码/验证码/扫码都行），会话会存进配置目录。

    用法： set DSH_EDGE_VISIBLE=1 && python dxy_source.py login-manual
    """
    os.environ["DSH_EDGE_VISIBLE"] = "1"
    browser = C._get_browser()
    if browser is None:
        return False
    try:
        browser.call("Page.navigate", url=HOME)
        time.sleep(8)
        browser.js(
            """(function(){var a=[...document.querySelectorAll('a,span,div,button')]
                .find(x=>(x.innerText||'').trim()==='登录' && x.children.length===0);
                if(a) a.click();})()"""
        )
        logger.info("💊 [用药助手] 浏览器已弹出，请在窗口里登录（%d 秒内完成）", wait_seconds)
        for _ in range(max(1, wait_seconds // 5)):
            time.sleep(5)
            header = str(browser.js("document.body.innerText") or "")[:60]
            if "登录" not in header:
                logger.info("💊 [用药助手] 检测到已登录")
                cookies = browser.call("Network.getAllCookies") or {}
                keep = [c for c in cookies.get("result", {}).get("cookies") or []
                        if "dxy.cn" in str(c.get("domain", ""))]
                with open(COOKIE_FILE, "w", encoding="utf-8") as handle:
                    json.dump(keep, handle, ensure_ascii=False)
                return True
        logger.warning("💊 [用药助手] 等待超时，仍未登录")
        return False
    finally:
        C.close()


def main() -> None:
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(sys.argv) > 1 and sys.argv[1] == "login":
        print("登录结果:", login())
        return
    if len(sys.argv) > 1 and sys.argv[1] == "login-manual":
        print("人工登录结果:", login_manual())
        return
    url = sys.argv[1] if len(sys.argv) > 1 else ""
    print(json.dumps(fetch(url), ensure_ascii=False, indent=2)[:3000])


if __name__ == "__main__":
    main()
