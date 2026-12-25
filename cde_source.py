"""CDE（国家药监局药审中心）上市药品信息 → 说明书链接。

为什么这么做（都实测过，别再改回简单方案）
--------------------------------------------
1. CDE 有瑞数反爬：``requests`` 直接请求列表页/附件一律 202；
   **headless 浏览器也过不去**，必须开「有窗口但移到屏幕外」的 Edge，用 CDP 驱动。
2. 附件直链 ``/main/att/download/<fileid>`` **换会话会 202**，而且非浏览器直下拿到的是
   **诱饵文档**（实测元数据标题是「盐酸西替利嗪」），所以给用户的链接是**详情页**，
   不是附件直链——详情页用任何浏览器打开都能过验证、再点「附件2 说明书」。
3. 搜索 + 详情两页就够，不需要下载 PDF，一次约 5–8 秒。

对外只有 ``fetch_manual_link(generic_name, manufacturer)``，任何失败都返回 None，
不抛异常、不阻断主流程；结果缓存在 ``snapshots/cde/``，同一药同一厂家只查一次。
"""
from __future__ import annotations

import atexit
import functools
import glob
import hashlib
import json
import logging
import os
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.request

try:  # 没装 websockets 就整个功能降级，不拖累主流程
    import websockets.sync.client as wsc
except Exception:  # noqa: BLE001
    wsc = None

logger = logging.getLogger(__name__)

LIST_URL = "https://www.cde.org.cn/main/xxgk/listpage/b40868b5e21c038a6aa8b4319d21b07d"
DETAIL_URL = "https://www.cde.org.cn/main/xxgk/postmarketpage?acceptidCODE={acceptid}"
SECTION_ID = "content_b40868b5e21c038a6aa8b4319d21b07d"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "snapshots", "cde")
MANUAL_DIR = os.path.join(BASE_DIR, "data", "manuals")

CHROME_CANDIDATES = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
)
EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)

_browser = None
_browser_error = ""
BROWSER_ERROR_MESSAGE = "浏览器失败，请稍后重试"
_browser_lock = threading.RLock()


def with_browser_lock(func):
    """把整个浏览器操作串行化。

    NMPA/CDE/丁香/Bing 共用一个浏览器和一个 CDP websocket；并发查询时
    页面的导航、分类切换、读取结果会互相打断，日志里会出现
    ``cannot call recv while another thread is already running recv``。
    这里用可重入锁保证同一时间只有一个完整流程在使用浏览器。
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with _browser_lock:
            return func(*args, **kwargs)

    return wrapper


class BrowserError(RuntimeError):
    """浏览器无法启动/崩溃；调用方必须把它当查询失败，不能当“没查到”。"""


def _browser_paths() -> list[str]:
    paths: list[str] = []
    env_path = os.getenv("DSH_BROWSER_PATH", "").strip()
    if env_path and os.path.exists(env_path):
        paths.append(env_path)
    # Playwright 安装的 Chromium（优先，独立于用户日常浏览器）
    playwright_globs = (
        os.path.expandvars(r"%LOCALAPPDATA%\ms-playwright\chromium-*\chrome-win64\chrome.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\ms-playwright\chromium-*\chrome-win\chrome.exe"),
        os.path.expandvars(r"%USERPROFILE%\AppData\Local\ms-playwright\chromium-*\chrome-win64\chrome.exe"),
        os.path.expandvars(r"%USERPROFILE%\AppData\Local\ms-playwright\chromium-*\chrome-win\chrome.exe"),
    )
    for pattern in playwright_globs:
        matches = sorted(glob.glob(pattern))
        if matches:
            paths.append(matches[-1])
    for path in CHROME_CANDIDATES:
        if os.path.exists(path):
            paths.append(path)
    for path in EDGE_CANDIDATES:
        if os.path.exists(path):
            paths.append(path)
    # 同名去重，保持优先级
    return list(dict.fromkeys(paths))


def _browser_path() -> str:
    paths = _browser_paths()
    return paths[0] if paths else ""


class _Browser:
    """一个只做「打开页面 + 执行 JS」的最小 CDP 客户端。"""

    def __init__(self, path: str = "", port: int | None = None):
        self.browser_path = path
        self.port = port or random.randint(9400, 9800)
        self.proc = None
        self.ws = None
        self._mid = 0

    def start(self) -> bool:
        if wsc is None:
            return False
        browser_path = self.browser_path or _browser_path()
        if not browser_path:
            return False
        # 持久化配置目录：登录态（比如用药助手）能跨进程保留，不用每次登录
        default_profile = (
            ".browser-profile"
            if os.path.normcase(browser_path).find("ms-playwright") >= 0
            else ".edge-profile"
        )
        profile = (
            os.getenv("DSH_BROWSER_PROFILE")
            or (os.getenv("DSH_EDGE_PROFILE") if default_profile == ".edge-profile" else "")
            or os.path.join(os.path.dirname(os.path.abspath(__file__)), default_profile)
        )
        os.makedirs(profile, exist_ok=True)
        # DSH_EDGE_VISIBLE=1 时把窗口放到屏幕里（登录/过验证码时需要人看着）
        visible = os.getenv("DSH_EDGE_VISIBLE", "").strip() in ("1", "true", "yes")
        pos = "200,120" if visible else "-2400,-2400"
        self.proc = subprocess.Popen(
            [browser_path, "--disable-gpu", "--disable-background-mode", "--no-first-run", f"--window-position={pos}",
             "--window-size=1280,900", f"--user-data-dir={profile}",
             f"--remote-debugging-port={self.port}", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        target = None
        for _ in range(40):
            if self.proc is not None and self.proc.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=2) as resp:
                    targets = json.loads(resp.read())
                target = next((t for t in targets if t.get("type") == "page"), None)
                if target:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        if not target:
            self.stop()
            return False
        self.ws = wsc.connect(target["webSocketDebuggerUrl"], max_size=None, legacy=True)
        try:
            self._raw_call("Page.enable")
            self._raw_call("Network.enable")
        except Exception as exc:  # noqa: BLE001
            logger.warning("📘 [CDE] 浏览器初始化 CDP 失败: %s", exc)
            self.stop()
            return False
        return True

    def _raw_call(self, method: str, **params):
        with _browser_lock:
            self._mid += 1
            mid = self._mid
            if self.ws is None:
                raise RuntimeError("browser websocket is not open")
            self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
            while True:
                msg = json.loads(self.ws.recv())
                if msg.get("id") == mid:
                    return msg

    def call(self, method: str, **params):
        with _browser_lock:
            try:
                return self._raw_call(method, **params)
            except Exception as exc:  # noqa: BLE001
                # no close frame / keepalive timeout 后 websocket 已死，但对象还在；
                # 必须关掉旧浏览器并重建一次，否则后面每个产品都会重复失败等待。
                logger.warning("📘 [CDE] 浏览器连接断开，重建后重试: %s", exc)
                self.stop()
                if not self.start():
                    raise
                return self._raw_call(method, **params)

    def js(self, expression: str):
        result = self.call("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        body = result.get("result", {})
        if body.get("exceptionDetails"):
            return None
        return body.get("result", {}).get("value")

    def open(self, url: str, needle: str | None = None, seconds: int = 25, min_length: int = 20000) -> bool:
        """打开页面并等它真的渲染出来（瑞数验证页很短，用 body 关键词判到位）。"""
        self.call("Page.navigate", url=url)
        for _ in range(seconds):
            time.sleep(1)
            length = self.js("document.documentElement.outerHTML.length") or 0
            if isinstance(length, int) and length > min_length:
                if not needle or self.js(f"(document.body.innerText||'').includes({json.dumps(needle)})"):
                    return True
        return False

    def show_window(self) -> bool:
        """把浏览器窗口从屏幕外移回屏幕并置前，供人工完成网站验证。"""
        try:
            info = self.call("Browser.getWindowForTarget").get("result") or {}
            window_id = info.get("windowId")
            if window_id is None:
                logger.warning("浏览器窗口置前失败：未取得 windowId")
                return False
            moved = self.call(
                "Browser.setWindowBounds", windowId=window_id,
                bounds={"left": 80, "top": 60, "width": 1280, "height": 900,
                        "windowState": "normal"},
            )
            if moved.get("error"):
                logger.warning("浏览器窗口移到屏幕内失败: %s", moved.get("error"))
                return False
            front = self.call("Page.bringToFront")
            if front.get("error"):
                logger.warning("浏览器窗口置前失败: %s", front.get("error"))
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("浏览器窗口置前异常: %s", exc)
            return False

    def stop(self) -> None:
        """优先用 CDP Browser.close 正常关闭，避免 Edge 下次弹「还原页面」。"""
        try:
            if self.ws is not None:
                try:
                    self.ws.send(json.dumps({"id": 999999, "method": "Browser.close"}))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self.ws.close()
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            pass
        self.ws = None
        if self.proc is not None:
            try:
                self.proc.wait(timeout=6)
            except Exception:  # noqa: BLE001
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=3)
                except Exception:  # noqa: BLE001
                    try:
                        self.proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
            self.proc = None


@with_browser_lock
def _get_browser() -> _Browser | None:
    global _browser, _browser_error
    if _browser_error:
        return None
    if (
        _browser is not None
        and _browser.ws is not None
        and _browser.proc is not None
        and _browser.proc.poll() is None
    ):
        return _browser
    # 浏览器进程没了就重新起一个；常驻复用，不再每个查询都关
    if _browser is not None:
        _browser = None
    for path in _browser_paths():
        for attempt in range(2):
            browser = _Browser(path)
            if browser.start():
                _browser = browser
                _browser_error = ""
                return _browser
            browser.stop()
            logger.warning("📘 [CDE] 浏览器启动失败（%s），第 %d 次重试", path, attempt + 1)
            time.sleep(1)
    _browser_error = BROWSER_ERROR_MESSAGE
    logger.error("📘 [CDE] 浏览器启动失败，本次查询按失败处理")
    return None


def browser_error() -> str:
    return _browser_error


def clear_browser_error() -> None:
    global _browser_error
    _browser_error = ""


def ensure_browser() -> _Browser:
    """供需要浏览器的查询入口主动检查；失败抛 BrowserError。"""
    browser = _get_browser()
    if browser is None:
        raise BrowserError(_browser_error or BROWSER_ERROR_MESSAGE)
    return browser


@with_browser_lock
def close() -> None:
    """关闭常驻浏览器；只在服务退出/手工命令结束时调用，不在每次查询后调用。"""
    global _browser, _browser_error
    if _browser is not None:
        _browser.stop()
        _browser = None
    _browser_error = ""


atexit.register(close)


def _cache_path(generic_name: str, manufacturer: str) -> str:
    key = hashlib.sha1(f"{generic_name}|{manufacturer}".encode("utf-8")).hexdigest()
    return os.path.join(CACHE_DIR, f"{key}.json")


def _read_cache(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001
        return None


def _write_cache(path: str, data: dict) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        logger.debug("📘 [CDE] 缓存写入失败: %s", exc)


def _search(browser: _Browser, generic_name: str, manufacturer: str) -> list[dict]:
    """在「上市药品信息」里按药品名 + 企业名检索，返回行列表。"""
    if not browser.open(LIST_URL, needle="上市药品信息"):
        logger.info("📘 [CDE] 列表页没打开（可能被反爬拦了）")
        return []
    browser.js(f"""(function(){{
        var s=document.querySelector('#{SECTION_ID}');
        if(!s) return 'no-section';
        var d=s.querySelector('#drugname2');
        var c=s.querySelector('#company2');
        if(d){{d.value={json.dumps(generic_name)};
              d.dispatchEvent(new Event('input',{{bubbles:true}}));}}
        if(c){{c.value={json.dumps(manufacturer)};
              c.dispatchEvent(new Event('input',{{bubbles:true}}));}}
        var b=s.querySelector('button.searchBtn');
        if(b) b.click();
        return 'ok';
    }})()""")
    time.sleep(4)
    rows = browser.js(f"""JSON.stringify([...document.querySelectorAll('#{SECTION_ID} table tbody tr')]
        .map(r=>{{var c=[...r.children].map(x=>x.innerText.trim());
                return {{cells: c, handle: r.getAttribute('ondblclick')||''}};}})
        .filter(x=>x.handle))""")
    try:
        return json.loads(rows) if rows else []
    except Exception:  # noqa: BLE001
        return []


def _attachments(browser: _Browser, acceptid: str) -> list[dict]:
    """打开详情页，取出附件（说明书/技术审评报告）。"""
    # 详情页本身只有 ~9KB，阈值要给小；用「受理号」判断是否过了验证页
    if not browser.open(DETAIL_URL.format(acceptid=acceptid), needle="受理号", seconds=15, min_length=3000):
        return []
    time.sleep(2)
    raw = browser.js("""JSON.stringify([...document.querySelectorAll('a[data-fileid]')]
        .map(a=>{var f=a.getAttribute('data-filename')||'';
                 return {name:f, href:a.getAttribute('data-fileid')};}))""")
    try:
        return json.loads(raw) if raw else []
    except Exception:  # noqa: BLE001
        return []


_CITY_WORDS = ("上海", "北京", "广州", "深圳", "江苏", "浙江", "山东", "四川", "湖北", "湖南",
               "广东", "天津", "重庆", "苏州", "南京", "杭州", "成都", "无锡", "常州", "苏州")
_COMPANY_TAILS = ("股份有限公司", "有限责任公司", "有限公司", "生物制药", "生物科技", "生物技术",
                  "制药", "药业", "医药", "集团", "公司", "厂")


def _company_keywords(manufacturer: str) -> list[str]:
    """把「上海复宏汉霖生物制药有限公司」压成 CDE 检索框能用的关键词。

    CDE 的企业名称框是按全称包含匹配的，直接丢全称常常检不到，所以要给出
    「全称 → 去掉城市前缀和公司后缀的核心名」几个候选，逐个试。
    """
    original = str(manufacturer or "")
    raw = re.sub(r"\s", "", original)
    if not raw:
        return [""]
    out = [raw]
    core = raw
    changed = True
    while changed and len(core) > 2:
        changed = False
        for word in _CITY_WORDS:
            if core.startswith(word) and len(core) > len(word) + 1:
                core = core[len(word):]
                changed = True
                break
        for word in _COMPANY_TAILS:
            if core.endswith(word) and len(core) > len(word) + 1:
                core = core[: -len(word)]
                changed = True
                break
    if 2 <= len(core) <= 10 and core not in out:
        out.append(core)
    # 外资厂家：CDE 里通常同时挂着英文和中文主体，英文名先用第一个词试
    match = re.match(r"^([A-Za-z][A-Za-z\-]{2,})", original.strip())
    if match and match.group(1) not in out:
        out.append(match.group(1))
    return out


def _name_matches(generic_name: str, cde_name: str) -> bool:
    """CDE 的药品名和我们的通用名是否同一个（允许剂型后缀差异）。"""
    a = normalize_name(generic_name)
    b = normalize_name(cde_name)
    if not a or not b:
        return False
    # 「注射用环磷酰胺」和 CDE 的「环磷酰胺」是同一个药，先比去掉剂型词的核心名
    core_a, core_b = _name_core(a), _name_core(b)
    if core_a and core_b and core_a == core_b:
        return True
    return a == b or b.startswith(a) or a.startswith(b)


_FORM_PREFIXES = ("注射用", "吸入用", "外用", "口服", "复方", "精制")
_FORM_SUFFIXES = ("注射液", "注射剂", "缓释片", "控释片", "分散片", "咀嚼片", "薄膜衣片", "片",
                  "胶囊", "颗粒", "散", "丸", "乳膏", "凝胶", "滴眼液", "栓", "糖浆",
                  "口服溶液", "口服液", "混悬液", "喷雾剂", "气雾剂", "贴剂")


def _name_core(text: str) -> str:
    value = str(text or "")
    for prefix in _FORM_PREFIXES:
        if value.startswith(prefix) and len(value) > len(prefix) + 1:
            value = value[len(prefix):]
            break
    for suffix in sorted(_FORM_SUFFIXES, key=len, reverse=True):
        if value.endswith(suffix) and len(value) > len(suffix) + 1:
            value = value[: -len(suffix)]
            break
    return value


def normalize_name(text: str) -> str:
    value = unicodedata.normalize("NFKC", str(text or ""))
    return re.sub(r"\s+", "", value)


def _pick_row(rows: list[dict], generic_name: str, manufacturer: str) -> dict | None:
    """按企业名匹配；企业名对不上时退而取药品名完全一致的第一行。"""
    if not rows:
        return None
    company = re.sub(r"\s", "", manufacturer or "")

    def companies(row) -> str:
        return re.sub(r"\s", "", "".join(row.get("cells", [])[5:6]))

    def drug_name(row) -> str:
        cells = row.get("cells", [])
        return cells[2] if len(cells) > 2 else ""

    named = [r for r in rows if _name_matches(generic_name, drug_name(r))]
    if not named:
        return None
    # 药名完全一致的优先（利妥昔单抗 vs 利妥昔单抗注射液（皮下注射））
    same = [r for r in named if normalize_name(drug_name(r)) == normalize_name(generic_name)]
    pool = same or named
    exact = [r for r in pool if company and (company in companies(r) or companies(r).startswith(company))]
    return (exact or pool)[0]


def _download_manual(browser: _Browser, acceptid: str) -> str:
    """在详情页点「说明书」附件，让浏览器把 PDF 下载下来，存到 manuals/ 并返回路径。

    为什么必须走浏览器点击：同一个附件的直链换个会话就给假文档（实测下载到
    「盐酸西替利嗪.doc」），只有页面内的下载入口能拿到真说明书。
    """
    os.makedirs(MANUAL_DIR, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="cde_download_")
    try:
        browser.call("Page.setDownloadBehavior", behavior="allow", downloadPath=tmp)
        clicked = browser.js(
            """(function(){
                var a=[...document.querySelectorAll('a[data-fileid]')]
                        .find(x=>/说明书/.test(x.getAttribute('data-filename')));
                if(!a) return 'no-anchor';
                a.click();
                return 'ok';
            })()"""
        )
        if clicked != "ok":
            return ""
        for _ in range(30):
            files = [f for f in os.listdir(tmp) if not f.endswith(".crdownload")]
            if files:
                src = os.path.join(tmp, files[0])
                with open(src, "rb") as f:
                    is_pdf = f.read(4) == b"%PDF"
                target = os.path.join(MANUAL_DIR, f"{acceptid}.pdf" if is_pdf else f"{acceptid}.doc")
                shutil.move(src, target)
                return target
            time.sleep(1)
        return ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("📘 [CDE] 说明书下载失败 %s: %s", acceptid, exc)
        return ""
    finally:
        try:
            browser.call("Page.setDownloadBehavior", behavior="deny")
        except Exception:  # noqa: BLE001
            pass


@with_browser_lock
def fetch_manual_link(generic_name: str, manufacturer: str = "") -> dict | None:
    """查一个药品的说明书详情页链接。

    返回 ``{"detail_url", "manual_file", "acceptid", "source"}``；查不到返回 None。
    """
    generic_name = str(generic_name or "").strip()
    if not generic_name:
        return None
    cache_path = _cache_path(generic_name, manufacturer)
    cached = _read_cache(cache_path)
    if cached:
        return cached

    browser = _get_browser()
    if browser is None:
        return None
    try:
        row = None
        for keyword in _company_keywords(manufacturer):
            rows = _search(browser, generic_name, keyword)
            row = _pick_row(rows, generic_name, keyword)
            if row:
                break
        if not row:
            logger.info("📘 [CDE] 没检索到: %s / %s", generic_name, manufacturer)
            return None
        match = re.search(r"openListDrugInfoDetail\('([0-9a-f]+)'\)", row.get("handle", ""))
        if not match:
            match = re.search(r"acceptidCODE=([0-9a-f]+)", row.get("handle", ""))
        if not match:
            return None
        acceptid = match.group(1)
        attachments = _attachments(browser, acceptid)
        manual = next((a for a in attachments if "说明书" in a.get("name", "")), None)
        if not manual:
            logger.info("📘 [CDE] 该条没有说明书附件: %s (acceptid=%s)", generic_name, acceptid)
            return None
        existing = os.path.join(MANUAL_DIR, f"{acceptid}.pdf")
        local = existing if os.path.exists(existing) else ""
        for attempt in range(2):
            if local:
                break
            local = _download_manual(browser, acceptid)
            if not local:
                logger.warning("📘 [CDE] %s 说明书第 %d 次下载失败", generic_name, attempt + 1)
        if not local:
            logger.warning("📘 [CDE] %s 说明书下载失败，保留来源页", generic_name)
        data = {
            "detail_url": DETAIL_URL.format(acceptid=acceptid),
            "manual_file": manual.get("name", ""),
            "acceptid": acceptid,
            "pdf_rel": f"/manual/{acceptid}" if local else "",
            "local_path": local,
            "source": "cde",
        }
        _write_cache(cache_path, data)
        logger.info("📘 [CDE] 说明书链接: %s → %s", generic_name, data["detail_url"])
        return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("📘 [CDE] 查询失败 %s: %s", generic_name, exc)
        return None


def main() -> None:
    """手工验证：python cde_source.py 利妥昔单抗 复宏汉霖"""
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    drug = sys.argv[1] if len(sys.argv) > 1 else "利妥昔单抗注射液"
    company = sys.argv[2] if len(sys.argv) > 2 else ""
    try:
        print(json.dumps(fetch_manual_link(drug, company), ensure_ascii=False, indent=2))
    finally:
        close()


if __name__ == "__main__":
    main()
