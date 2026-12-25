"""NMPA 数据查询（datasearch.nmpa.gov.cn）：查「境外生产药品 / 境内生产药品」拿官方商品名。

requests 直连返回 412（和 CDE 一样的反爬），必须用真浏览器；这里复用 cde_source 的
「Edge 移到屏幕外 + CDP」驱动。

用法：
    python nmpa_source.py 环磷酰胺
    >>> {'found': True, 'scope': '境外生产药品', 'brand_name': '安道生', ...}
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time

import cde_source as C

logger = logging.getLogger(__name__)


class NmpaError(RuntimeError):
    """NMPA 查询本身不可信（分类没切过去/浏览器不可用），不能当成“没查到”。"""


NMPA_BLOCK_BASE_SECONDS = 180
NMPA_BLOCK_MAX_SECONDS = 900
NMPA_BLOCK_STATUSES = (400, 403, 429)
_nmpa_blocked_until = 0.0
_nmpa_block_strikes = 0
_nmpa_block_reason = ""
_MANUAL_VERIFY_REASON = "等待人工完成 NMPA 安全验证"


def _nmpa_block_message(reason: str, seconds: int) -> str:
    return f"NMPA 数据查询站暂不可用（{reason}），约 {seconds} 秒后再试"


def _ensure_nmpa_available() -> None:
    """站点明确返回 400/空页时，期间内直接快速失败，避免每行都等 20 秒。"""
    remain = _nmpa_blocked_until - time.monotonic()
    if remain > 0:
        if _nmpa_block_reason == _MANUAL_VERIFY_REASON:
            raise NmpaError(
                "NMPA 等待人工完成安全验证：请在已弹出的浏览器窗口完成滑块验证，"
                "然后关闭浏览器窗口并重新查询。"
            )
        raise NmpaError(_nmpa_block_message(_nmpa_block_reason or "站点异常", int(remain) + 1))


def _mark_nmpa_blocked(reason: str) -> int:
    global _nmpa_blocked_until, _nmpa_block_strikes, _nmpa_block_reason
    _nmpa_block_strikes += 1
    delay = min(
        NMPA_BLOCK_MAX_SECONDS,
        NMPA_BLOCK_BASE_SECONDS * (2 ** (_nmpa_block_strikes - 1)),
    )
    _nmpa_blocked_until = time.monotonic() + delay
    _nmpa_block_reason = reason
    return delay


def _mark_nmpa_ok() -> None:
    global _nmpa_blocked_until, _nmpa_block_strikes, _nmpa_block_reason
    _nmpa_blocked_until = 0.0
    _nmpa_block_strikes = 0
    _nmpa_block_reason = ""


def clear_manual_verification() -> None:
    """用户重新发起查询：解除上一轮“等待人工验证”的临时拦截，再试一次。"""
    if _nmpa_block_reason == _MANUAL_VERIFY_REASON:
        _mark_nmpa_ok()


def _page_load_state(browser) -> tuple[int, int]:
    """当前文档的 HTTP 状态码和 HTML 长度，用于识别 400 空页面。"""
    try:
        raw = browser.js(
            """JSON.stringify((function(){
                var nav=performance.getEntriesByType('navigation')[0]||{};
                return {
                    status: nav.responseStatus || 0,
                    html_len: document.documentElement.outerHTML.length
                };
            })())"""
        )
        state = json.loads(raw or "{}")
        return int(state.get("status") or 0), int(state.get("html_len") or 0)
    except Exception:  # noqa: BLE001
        return 0, 0


def _guard_blocked_page(browser, label: str) -> tuple[int, int]:
    """检索页/详情页只要出现 4xx 空页面，立即熔断并抛出明确错误。"""
    status, html_len = _page_load_state(browser)
    if status in NMPA_BLOCK_STATUSES and html_len < 200:
        reason = f"{label} HTTP {status} 空页面"
        delay = _mark_nmpa_blocked(reason)
        logger.warning(
            "🏛️ [NMPA] %s返回 HTTP %d 空页面（%d 字节），疑似反爬限流；暂停 NMPA 查询 %d 秒",
            label, status, html_len, delay,
        )
        raise NmpaError(_nmpa_block_message(reason, delay))
    return status, html_len


class NmpaRows(list):
    """结果行；total 是本次实际收集到的全部页记录数（不是当前页条数）。"""

    total = 0


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.path.join(BASE_DIR, "snapshots", "nmpa")
SEARCH_URL = "https://datasearch.nmpa.gov.cn/datasearch/search-result.html"
SCOPES = ("境外生产药品", "境内生产药品")

_FORM_PREFIXES = ("注射用", "吸入用", "外用", "口服", "复方", "精制")
_FORM_SUFFIXES = (
    "注射液", "注射剂", "缓释片", "控释片", "分散片", "咀嚼片", "薄膜衣片", "片", "胶囊",
    "颗粒", "散", "丸", "乳膏", "凝胶", "滴眼液", "滴耳液", "栓", "糖浆", "口服溶液",
    "口服液", "混悬液", "喷雾剂", "气雾剂", "贴剂",
)


def _core(name: str) -> str:
    """「注射用环磷酰胺」「环磷酰胺片」都还原成「环磷酰胺」；「注射用异环磷酰胺」还原成「异环磷酰胺」。"""
    text = re.sub(r"\s", "", str(name or ""))
    for prefix in _FORM_PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix) + 1:
            text = text[len(prefix):]
            break
    for suffix in sorted(_FORM_SUFFIXES, key=len, reverse=True):
        if text.endswith(suffix) and len(text) > len(suffix) + 1:
            text = text[: -len(suffix)]
            break
    return text


def _cache_path(name: str) -> str:
    os.makedirs(CACHE_DIR, exist_ok=True)
    digest = hashlib.sha256(str(name).encode("utf-8")).hexdigest()[:40]
    return os.path.join(CACHE_DIR, f"{digest}.json")


def _read_cache(path: str):
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:  # noqa: BLE001
        return None
    return None


def _write_cache(path: str, data) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:  # noqa: BLE001
        pass


_REG_YEAR_RE = re.compile(r"(?:HJ|HC|H|S|Z|B|J)?(19\d{2}|20\d{2})")


def _reg_year(reg_no: str) -> int:
    """从注册证号里取年份：国药准字HJ20140149 → 2014（用于挑「时间最早」的那条）。"""
    match = _REG_YEAR_RE.search(str(reg_no or ""))
    return int(match.group(1)) if match else 9999


_ORIGIN_LOOKAHEAD = 6
_ORIGIN_MFR_DATA: dict | None = None


def _origin_manufacturer(text: str) -> str:
    """把持有人/生产单位对回原研厂家字典；返回标准名，对不上返回空。"""
    global _ORIGIN_MFR_DATA
    if _ORIGIN_MFR_DATA is None:
        try:
            with open(os.path.join(BASE_DIR, "origin_manufacturers.json"),
                      "r", encoding="utf-8") as f:
                _ORIGIN_MFR_DATA = json.load(f)
        except Exception:  # noqa: BLE001
            _ORIGIN_MFR_DATA = {}
    low = re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", "", str(text or "").lower())
    if not low:
        return ""
    for standard, aliases in (_ORIGIN_MFR_DATA or {}).items():
        for alias in [standard] + list(aliases or []):
            key = re.sub(r"[^0-9a-z\u4e00-\u9fa5]+", "", str(alias or "").lower())
            if key and key in low:
                return str(standard)
    return ""


def _origin_from_reg_category(reg_cat: str) -> str:
    """NMPA 详情若带注册分类，直接识别原研/改良/仿制。"""
    clean = str(reg_cat or "").replace(" ", "")
    if not clean:
        return ""
    match = re.search(r"(\d(?:\.\d)?类)", clean)
    if not match:
        if "创新" in clean or "原研" in clean:
            return "原研"
        if "改良" in clean:
            return "改良型新药"
        if "仿制" in clean or "类似药" in clean:
            return "仿制"
        return ""
    cls = match.group(1)
    if cls in ("1类", "5.1类"):
        return "原研"
    if cls in ("2类", "2.1类", "2.2类", "2.3类", "2.4类"):
        return "改良型新药"
    if cls in ("3类", "4类", "5.2类"):
        return "仿制"
    return ""


def _detail_is_api(product_name: str, detail: dict) -> bool:
    """原料药不能作为产品/原研行返回。"""
    form = _detail_get(detail, "剂型（中文）", "剂型")
    if "原料药" in form or "药用辅料" in form:
        return True
    # 名称本身不带剂型、详情也没给出剂型，基本就是原料药
    return bool(product_name and _core(product_name) == product_name and not form)


def _same_product_name(product_name: str, name: str) -> bool:
    """「奥马珠单抗α」「聚乙二醇干扰素α-2a/α-2b」都归到同一条查询。

    只认生物药的命名后缀（希腊字母，或 -2a/-2b 这种亚型后缀）；
    「注射用异环磷酰胺」仍然不会被当成「环磷酰胺」。
    """
    left, right = _core(product_name), _core(name)
    if not left or not right:
        return False
    if left == right:
        return True
    if left.startswith(right):
        rest = left[len(right):]
    elif right.startswith(left):
        rest = right[len(left):]
    else:
        return False
    return bool(rest) and re.fullmatch(
        r"(?:[α-ωΑ-Ω]+(?:-\d+[A-Za-z]?)?|-\d+[A-Za-z]?)", rest
    ) is not None


_VARIANT_SUFFIX_RE = re.compile(r"(?:[α-ωΑ-Ω]+)?-\d+[A-Za-z]?")


def _variant_key(product_name: str, search_name: str) -> str:
    """同一基础名下，-2a/-2b 这类亚型分开建档；奥马珠单抗α 仍归到基础名。"""
    base = _core(search_name)
    core = _core(product_name)
    if not base or not core or core == base:
        return core or base
    if core.startswith(base):
        rest = core[len(base):]
        if _VARIANT_SUFFIX_RE.fullmatch(rest):
            return core
        return base
    return core


def _scope_active(browser, scope: str) -> bool:
    """确认页面真的切到指定数据分类（「搜索结果： 境外生产药品」），防止悄悄查成境内。"""
    text = re.sub(r"\s+", "", str(browser.js("document.body.innerText") or ""))
    index = text.find("搜索结果")
    return index >= 0 and scope in text[index:index + 30]


def _selected_scope_text(browser) -> str:
    """读取 NMPA 分类级联选择器当前选中的标签（搜索前也能判断）。

    页面上的分类是 el-cascader（药品 → 境内/境外生产药品），不是 el-select；
    多选后选中值显示在 .el-tag 里。
    """
    raw = browser.js(
        """JSON.stringify((function(){
            var out=[];
            [...document.querySelectorAll('.el-cascader .el-tag')].forEach(function(x){
                var t=(x.innerText||'').trim();
                if(t) out.push(t);
            });
            [...document.querySelectorAll('.el-select input')].forEach(function(i){
                var v=(i.value||'').trim(); if(v) out.push(v);
            });
            [...document.querySelectorAll('li.el-select-dropdown__item.selected')].forEach(function(x){
                var t=(x.innerText||'').trim(); if(t) out.push(t);
            });
            [...document.querySelectorAll('.el-select .el-tag, .el-select .el-select__tags-text')].forEach(function(x){
                var t=(x.innerText||'').trim(); if(t) out.push(t);
            });
            return out;
        })())"""
    )
    try:
        items = json.loads(raw or "[]")
    except Exception:  # noqa: BLE001
        return ""
    return ",".join(str(x) for x in items)


def _select_scope(browser, scope: str) -> bool:
    """通过分类级联选择器切到指定分类，并确认真的选中了。

    NMPA 的分类是 el-cascader（第一级「药品」，第二级「境内/境外生产药品」），
    多选节点必须点节点里的 checkbox；点文字不会选中。
    """
    # 用当前选中标签判断；不能用搜索前的「搜索结果」文本（此时还没有这段文字）
    if scope in _selected_scope_text(browser):
        return True
    for attempt in range(2):
        # 先清掉页面恢复的旧分类标签
        browser.js(
            """(function(){
                var tags=[...document.querySelectorAll('.el-cascader .el-tag__close')];
                tags.forEach(function(x){x.click();});
                return tags.length;
            })()"""
        )
        time.sleep(1)
        browser.js(
            """(function(){
                var labels=[...document.querySelectorAll('.el-cascader-node')]
                    .filter(x=>x.getClientRects().length>0);
                if(!labels.some(x=>(x.innerText||'').trim()==='药品')){
                    var c=document.querySelector('.el-cascader');
                    if(c) c.click();
                }
                return 'opened';
            })()"""
        )
        time.sleep(1)
        expanded = browser.js(
            """(function(){
                var node=[...document.querySelectorAll('.el-cascader-node')]
                    .find(x=>x.getClientRects().length>0 && (x.innerText||'').trim()==='药品');
                if(node){node.click(); return 'ok';}
                return 'no-node';
            })()"""
        )
        time.sleep(1)
        clicked = browser.js(
            """(function(){
                var scope = %s;
                var node=[...document.querySelectorAll('.el-cascader-node')]
                    .find(x=>x.getClientRects().length>0 && (x.innerText||'').trim()===scope);
                if(!node) return 'no-node';
                var cb=node.querySelector('.el-checkbox__original')
                    || node.querySelector('.el-checkbox__inner')
                    || node.querySelector('.el-checkbox');
                if(!cb) return 'no-checkbox';
                cb.click();
                return 'ok';
            })()""" % json.dumps(scope)
        )
        time.sleep(2)
        browser.js("document.body.click()")
        time.sleep(0.5)
        if scope in _selected_scope_text(browser):
            return True
        logger.warning("🏛️ [NMPA] 第 %d 次没选中「%s」（展开=%s，点击=%s）",
                       attempt + 1, scope, expanded, clicked)
    return False


def _parse_result_rows(browser) -> list[dict]:
    """解析 NMPA 结果页当前页的表格行。"""
    raw = browser.js(
        """JSON.stringify((function(){
            var all=[...document.querySelectorAll('table tr')]
                .map(tr=>[...tr.querySelectorAll('th,td')].map(td=>(td.innerText||'').trim()))
                .filter(cells=>cells.length>=4);
            var header=all.find(cells=>cells.some(x=>x.includes('序号'))
                && cells.some(x=>x.includes('批准文号')||x.includes('注册证号'))) || [];
            var rows=all.filter(cells=>/^\\s*\\d+\\s*$/.test(cells[0]||''));
            return {header:header, rows:rows};
        })())"""
    )
    try:
        parsed = json.loads(raw or "{}")
    except Exception:  # noqa: BLE001
        return []
    header = parsed.get("header") or []
    rows = parsed.get("rows") or []

    def _col(*names: str) -> int:
        for index, cell in enumerate(header):
            if any(name in cell for name in names):
                return index
        return -1

    reg_col = _col("批准文号", "注册证号")
    name_col = _col("产品名称")
    mfr_col = _col("生产单位", "生产厂商", "上市许可持有人")
    code_col = _col("药品本位码")
    if reg_col < 0:
        reg_col = 1
    if name_col < 0:
        name_col = 2
    if code_col < 0:
        code_col = 4
    out = []
    for cells in rows:
        if not cells or len(cells) <= max(reg_col, name_col):
            continue
        # 境外表没有「生产单位」列，此时 manufacturer 留空，后面从详情页取
        out.append({
            "reg_no": cells[reg_col],
            "product_name": cells[name_col],
            "manufacturer": cells[mfr_col] if 0 <= mfr_col < len(cells) else "",
            "code": cells[code_col] if 0 <= code_col < len(cells) else "",
        })
    return out


def _pager_state(browser) -> dict:
    """当前分页状态：页码列表、当前页、上一页/下一页是否禁用。"""
    try:
        data = json.loads(browser.js(
            """JSON.stringify((function(){
                var p=document.querySelector('.el-pagination');
                if(!p) return {pages:1,active:1,nextDisabled:true,prevDisabled:true};
                var nums=[...p.querySelectorAll('.el-pager li.number')]
                    .map(x=>parseInt((x.innerText||'').trim(),10)).filter(n=>!isNaN(n));
                var active=p.querySelector('.el-pager li.number.active');
                var next=p.querySelector('button.btn-next');
                var prev=p.querySelector('button.btn-prev');
                return {
                    pages: Math.max(1, ...nums),
                    active: active ? parseInt(active.innerText, 10) : 1,
                    nextDisabled: !next || !!next.disabled,
                    prevDisabled: !prev || !!prev.disabled,
                };
            })())"""
        ) or "{}")
    except Exception:  # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _click_page_button(browser, selector: str) -> list[dict]:
    """点上一页/下一页，等到表格真的换页后返回新页的行。"""
    before = {r["reg_no"] for r in _parse_result_rows(browser)}
    clicked = browser.js(
        """(function(){
            var b=document.querySelector(%s);
            if(!b || b.disabled) return false;
            b.click(); return true;
        })()""" % json.dumps(selector)
    )
    if not clicked:
        return []
    for _ in range(30):
        time.sleep(0.5)
        rows = _parse_result_rows(browser)
        if rows and {r["reg_no"] for r in rows} != before:
            return rows
    return []


def _collect_all_pages(browser) -> list[dict]:
    """翻完结果页所有页，返回去重后的全部行。"""
    first = _parse_result_rows(browser)
    all_rows = list(first)
    seen = {r["reg_no"] for r in first}
    for _ in range(80):
        state = _pager_state(browser)
        if not state or state.get("nextDisabled", True):
            break
        page_rows = _click_page_button(browser, ".el-pagination button.btn-next")
        if not page_rows:
            break
        added = 0
        for row in page_rows:
            if row["reg_no"] in seen:
                continue
            seen.add(row["reg_no"])
            all_rows.append(row)
            added += 1
        if not added:
            break
    return all_rows


def _goto_row_page(browser, reg_no: str) -> bool:
    """翻到包含指定批准文号的页，供详情页按证号精确点击。"""
    target = str(reg_no or "").strip()
    if not target:
        return False
    for _ in range(5):  # 当前页优先（历史后退后通常已经在这里）
        if any(r["reg_no"] == target for r in _parse_result_rows(browser)):
            return True
        break

    # 往后翻
    for _ in range(80):
        state = _pager_state(browser)
        if not state or state.get("nextDisabled", True):
            break
        page_rows = _click_page_button(browser, ".el-pagination button.btn-next")
        if not page_rows:
            break
        if any(r["reg_no"] == target for r in page_rows):
            return True

    # 回到第一页，再从头找（目标可能在当前页之前）
    for _ in range(80):
        state = _pager_state(browser)
        if not state or state.get("prevDisabled", True):
            break
        page_rows = _click_page_button(browser, ".el-pagination button.btn-prev")
        if not page_rows:
            break
        if any(r["reg_no"] == target for r in page_rows):
            return True

    for _ in range(80):
        page_rows = _parse_result_rows(browser)
        if any(r["reg_no"] == target for r in page_rows):
            return True
        state = _pager_state(browser)
        if not state or state.get("nextDisabled", True):
            break
        page_rows = _click_page_button(browser, ".el-pagination button.btn-next")
        if not page_rows:
            break
    return False


def _open_and_search(browser, drug_name: str, scope: str,
                     all_pages: bool = True) -> list[dict] | None:
    """打开检索页 → 切到指定数据分类 → 输入药名 → 返回结果行。

    NMPA 每页只显示 10 条，默认翻完所有页；all_pages=False 只读当前页。
    """
    _ensure_nmpa_available()
    browser.call("Page.navigate", url=SEARCH_URL)
    ready = False
    for _ in range(20):
        time.sleep(1)
        ready = bool(browser.js(
            """(function(){
                return [...document.querySelectorAll('input.el-input__inner')]
                    .some(x=>(x.placeholder||'').includes('产品名称'));
            })()"""
        ))
        if ready:
            break
        # NMPA 被限流时会返回 HTTP 400 空页面，不能傻等满 20 秒，
        # 更不能逐行重复等。识别到后立即熔断，后续查询快速失败。
        _guard_blocked_page(browser, "检索页")
    if not ready:
        logger.warning("🏛️ [NMPA] 检索页没有加载出产品名称输入框")
        return None
    _mark_nmpa_ok()
    browser.js(
        """(function(){var x=[...document.querySelectorAll('button,span,a')]
               .find(e=>(e.innerText||'').trim()==='关闭'); if(x)x.click();})()"""
    )
    time.sleep(1)
    # 切分类 + 搜索：结果页上会写「搜索结果： 境外生产药品」，用这个确认没串台；
    # 串了就把分类再点一次重搜，绝不悄悄拿境内数据当境外
    for attempt in range(3):
        if not _select_scope(browser, scope):
            logger.warning("🏛️ [NMPA] 第 %d 次没选中「%s」，重试", attempt + 1, scope)
            continue
        filled = browser.js(
            """(function(){
                var i=[...document.querySelectorAll('input.el-input__inner')]
                    .find(x=>(x.placeholder||'').includes('产品名称'));
                if(!i) return 'no-input';
                i.focus(); i.value=%s;
                i.dispatchEvent(new Event('input',{bubbles:true}));
                var btn=[...document.querySelectorAll('button')].find(x=>x.querySelector('i.el-icon-search'));
                if(btn) btn.click();
                return 'ok';
            })()""" % json.dumps(str(drug_name))
        )
        for _ in range(15):
            time.sleep(1)
            if _scope_active(browser, scope):
                break
        else:
            logger.warning("🏛️ [NMPA] 第 %d 次没切到「%s」（输入=%s），重试",
                           attempt + 1, scope, filled)
            continue
        time.sleep(3)
        break
    else:
        logger.warning("🏛️ [NMPA] 始终没切到「%s」，放弃（不退回另一个分类）", scope)
        return None
    out = _collect_all_pages(browser) if all_pages else _parse_result_rows(browser)
    result = NmpaRows(out)
    result.total = len(out)
    return result


def _parse_detail_data(browser) -> dict:
    """解析当前详情页的两列键值表。"""
    raw = browser.js(
        """JSON.stringify([...document.querySelectorAll('table tr')]
            .map(tr=>[...tr.querySelectorAll('td')].map(td=>(td.innerText||'').trim()))
            .filter(c=>c.length>=2))"""
    )
    try:
        pairs = json.loads(raw or "[]")
    except Exception:  # noqa: BLE001
        return {}
    data = {}
    for cells in pairs:
        key = re.sub(r"\s", "", cells[0])
        value = cells[1].strip()
        if key and value and value not in ("－－－－", "----"):
            data[key] = value
    return data


def _read_detail(browser, reg_no: str) -> dict:
    """点开**这一行（按注册证号定位）**的「详情」，解析键值表。

    同一个药名有 5 条记录（不同年份/持证人），按药名找会点到第一条，
    必须按注册证号点，否则商品名和厂家会张冠李戴。
    """
    if not _goto_row_page(browser, reg_no):
        logger.warning("🏛️ [NMPA] %s 未在结果页找到对应行", reg_no)
        return {}
    clicked = browser.js(
        """(function(){
            var rows=[...document.querySelectorAll('table tr')];
            var target=rows.find(tr=>((tr.innerText||'').includes('%s')));
            if(!target) return 'no-row';
            var btn=[...target.querySelectorAll('button,span,a')]
                .find(e=>(e.innerText||'').trim()==='详情');
            if(!btn) return 'no-btn';
            btn.click(); return 'ok';
        })()""" % str(reg_no).replace("'", "")
    )
    if clicked != "ok":
        logger.warning("🏛️ [NMPA] %s 点击详情失败（%s）", reg_no, clicked)
        return {}
    opened = False
    data: dict = {}
    status, html_len = 0, 0
    # 详情页是异步渲染：不能只看 URL 变了就固定睡 2 秒。
    # 等到真正出现商品名/持有人/生产单位再返回；同时识别站点空页面。
    for _ in range(15):
        time.sleep(1)
        if not opened and _on_detail_page(browser):
            opened = True
        status, html_len = _guard_blocked_page(browser, "详情页")
        if not opened:
            continue
        data = _parse_detail_data(browser)
        if _detail_has_identity(data):
            return data
        body_text = str(browser.js("(document.body.innerText||'')") or "")
        if any(hint in body_text for hint in ("请完成安全验证", "向右滑动完成验证", "滑动验证")):
            shown = False
            try:
                shown = bool(browser.show_window())
            except Exception as exc:  # noqa: BLE001
                logger.warning("🏛️ [NMPA] 显示安全验证窗口失败: %s", exc)
            delay = _mark_nmpa_blocked(_MANUAL_VERIFY_REASON)
            if shown:
                logger.warning(
                    "🏛️ [NMPA] %s 要求安全验证：已显示浏览器窗口，等待人工完成滑块；"
                    "本轮停止，暂停自动查询 %d 秒",
                    reg_no, delay,
                )
                raise NmpaError(
                    "NMPA 要求安全验证：已打开浏览器验证窗口，请手动向右滑动完成验证，"
                    "然后关闭浏览器窗口，点击【我知道了】再重新查询。"
                )
            logger.warning(
                "🏛️ [NMPA] %s 要求安全验证，但浏览器窗口未能显示；暂停自动查询 %d 秒",
                reg_no, delay,
            )
            raise NmpaError(
                "NMPA 要求安全验证，但浏览器验证窗口未能显示；请稍后重新查询。"
            )
    if opened:
        logger.warning(
            "🏛️ [NMPA] %s 详情页已打开，但未解析到有效字段（HTTP %s，HTML %d 字节）",
            reg_no, status, html_len,
        )
    else:
        current = str(browser.js("location.href") or "")
        logger.warning("🏛️ [NMPA] %s 点击详情后未进入详情页（当前=%s）", reg_no, current[:160])
    return data


def _detail_has_identity(detail: dict) -> bool:
    return bool(
        _detail_get(detail, "商品名（中文）", "商品名")
        or _detail_get(detail, "上市许可持有人中文名称", "上市许可持有人英文名称", "上市许可持有人")
        or _detail_get(detail, "生产厂商（中文）", "生产厂商（英文）", "生产单位")
    )


def _candidate_result(row: dict, detail: dict, scope: str, total: int) -> dict:
    product_name = str(row.get("product_name") or "").strip()
    return {
        "found": True,
        "scope": scope,
        "search_total": int(total or 0),
        "reg_no": str(row.get("reg_no") or ""),
        "product_name": product_name,
        "brand_name": _detail_get(detail, "商品名（中文）", "商品名"),
        "holder": _detail_get(detail, "上市许可持有人中文名称",
                             "上市许可持有人英文名称", "上市许可持有人"),
        "manufacturer": _detail_get(detail, "生产厂商（中文）", "生产厂商（英文）", "生产单位"),
        "dosage_form": _detail_get(detail, "剂型（中文）", "剂型"),
        "specification": _detail_get(detail, "规格（中文）", "规格"),
        "reg_category": _detail_get(detail, "注册分类"),
        "country": _detail_get(detail, "厂商国家/地区（中文）", "厂商国家/地区（英文）"),
        "approved_date": _detail_get(detail, "发证日期", "批准日期"),
        "is_api": _detail_is_api(product_name, detail),
    }


def _read_candidate_detail(browser, drug_name: str, scope: str,
                           reg_no: str, cache: dict) -> dict:
    """读一行详情；返回时浏览器留在结果页，便于继续翻页/读下一行。"""
    reg = str(reg_no or "").strip()
    if not reg:
        return {}
    if reg in cache:
        return cache[reg]
    detail = _read_detail(browser, reg)
    if not _detail_has_identity(detail):
        # 当前页已经轮询读过；没有字段就停止，不重新搜索、不再点开详情页。
        logger.warning("🏛️ [NMPA] %s 详情页当前仍无有效字段，已停止读取（不重开页面）", reg)
    cache[reg] = detail
    if _on_detail_page(browser):
        _back_to_results(browser, drug_name, scope)
    return detail


def _merge_same_product_specs(browser, drug_name: str, scope: str,
                              result: dict, matches: list[dict],
                              selected_row: dict, details: dict) -> None:
    """合并同持有人、同商品名、同厂家、同产品名的多规格。"""
    specs = [result["specification"]] if result.get("specification") else []
    selected_mfr = str(selected_row.get("manufacturer") or "").strip()
    selected_name = str(selected_row.get("product_name") or "").strip()
    selected_holder = str(result.get("holder") or "").strip()
    selected_brand = str(result.get("brand_name") or "").strip()
    for other in matches:
        reg = str(other.get("reg_no") or "")
        if not reg or reg == result.get("reg_no"):
            continue
        if str(other.get("manufacturer") or "").strip() != selected_mfr:
            continue
        if str(other.get("product_name") or "").strip() != selected_name:
            continue
        detail = _read_candidate_detail(browser, drug_name, scope, reg, details)
        if not detail:
            continue
        if _detail_is_api(selected_name, detail):
            continue
        other_holder = _detail_get(
            detail, "上市许可持有人中文名称", "上市许可持有人英文名称", "上市许可持有人"
        ).strip()
        other_brand = _detail_get(detail, "商品名（中文）", "商品名").strip()
        # 同一生产单位可能同时代工原研和自有仿制药，持有人/商品名不同不能合并
        if selected_holder and other_holder and selected_holder != other_holder:
            continue
        if selected_brand and other_brand and selected_brand != other_brand:
            continue
        spec = _detail_get(detail, "规格（中文）", "规格").strip()
        if spec and spec not in specs:
            specs.append(spec)
        if len(specs) >= 8:
            break
    result["specification"] = "；".join(x for x in specs if x)


def _pick_origin_candidate(browser, search_name: str, scope: str,
                           matches: list[dict], total: int,
                           details: dict) -> tuple[dict, dict] | None:
    """药品级别选原研：先排除原料药，同厂家里优先原研厂家，找不到再取最早。"""
    def _key(row: dict) -> tuple[int, int, str]:
        product_name = str(row.get("product_name") or "")
        # 名称里带剂型的（片/胶囊/颗粒…）优先，不带剂型的原料药排后面
        has_form = 0 if _core(product_name) != product_name else 1
        return has_form, _reg_year(row.get("reg_no")), str(row.get("reg_no") or "")

    ordered = sorted(matches, key=_key)
    fallback = None
    checked = 0
    for row in ordered:
        reg = str(row.get("reg_no") or "")
        detail = _read_candidate_detail(browser, search_name, scope, reg, details)
        if not detail:
            continue
        if _detail_is_api(str(row.get("product_name") or ""), detail):
            continue
        candidate = _candidate_result(row, detail, scope, total)
        if fallback is None:
            fallback = (candidate, row)
        if scope == "境外生产药品":
            return candidate, row
        if _origin_from_reg_category(str(candidate.get("reg_category") or "")) == "原研":
            return candidate, row
        if (_origin_manufacturer(str(candidate.get("holder") or ""))
                or _origin_manufacturer(str(candidate.get("manufacturer") or ""))):
            return candidate, row
        checked += 1
        if checked >= _ORIGIN_LOOKAHEAD:
            break
    return fallback


@C.with_browser_lock
def lookup(drug_name: str) -> dict | None:
    """查官方数据：境外生产优先，其次境内；返回药品级别的原研行。

    NMPA 按产品名查会返回很多剂型/原料药，不能拿当前页第一条当原研：
    - 翻完所有页；
    - 排除原料药；
    - 优先境外；
    - 境内优先原研厂家（持有人/生产单位命中 origin_manufacturers.json），
      找不到再退到最早一条有剂型的产品。
    """
    name = str(drug_name or "").strip()
    if not name:
        return None
    # 药品级别：去掉剂型查整个通用名，而不是只查某个剂型
    search_name = _core(name) or name
    # v4：翻页、排除原料药、按持有人/原研厂家选原研；旧缓存不能再复用
    cache_path = _cache_path(f"lookup_v4::{search_name}")
    cached = _read_cache(cache_path)
    if cached:
        return cached
    _ensure_nmpa_available()

    browser = C._get_browser()
    if browser is None:
        raise NmpaError(C.BROWSER_ERROR_MESSAGE)
    result = None
    details: dict = {}
    try:
        for scope in SCOPES:
            rows = _open_and_search(browser, search_name, scope, all_pages=True)
            if rows is None:
                # 分类都切不过去 = 这次查询本身不可信，直接放弃，绝不拿境内冒充境外
                logger.warning("🏛️ [NMPA] %s 分类切换失败，放弃本次查询", search_name)
                raise NmpaError(C.BROWSER_ERROR_MESSAGE)
            matches = [r for r in rows if _same_product_name(r["product_name"], search_name)]
            if not matches:
                continue
            picked = _pick_origin_candidate(
                browser, search_name, scope, matches,
                int(getattr(rows, "total", 0) or 0), details,
            )
            if not picked:
                continue
            candidate, selected_row = picked
            _merge_same_product_specs(
                browser, search_name, scope, candidate, matches, selected_row, details
            )
            result = candidate
            logger.info(
                "🏛️ [NMPA] %s → %s / %s / %s（%s，%s）",
                search_name, candidate.get("product_name"), candidate.get("brand_name"),
                candidate.get("manufacturer"), candidate.get("scope"),
                candidate.get("reg_no"),
            )
            break
    except NmpaError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("🏛️ [NMPA] 查询失败 %s: %s", name, exc)
        result = None
    if result and (result.get("brand_name") or result.get("holder") or result.get("dosage_form")):
        _write_cache(cache_path, result)
    elif result:
        logger.warning("🏛️ [NMPA] %s 详情没解析出来，不缓存", name)
    return result


@C.with_browser_lock
def lookup_variants(drug_name: str) -> list[dict]:
    """基础名查询：按亚型（如 α-2a / α-2b）分别返回原研候选。

    普通药品只有一个候选，与原 lookup 行为一致；只有基础名同时命中多个
    `-2a/-2b` 亚型时才返回多条。结果会顺便写入各自亚型的 lookup_v4 缓存，
    避免后续按亚型建档时再次访问 NMPA。
    """
    name = str(drug_name or "").strip()
    if not name:
        return []
    search_name = _core(name) or name
    cache_path = _cache_path(f"lookup_variants_v1::{search_name}")
    cached = _read_cache(cache_path)
    if cached is not None:
        return cached
    _ensure_nmpa_available()

    browser = C._get_browser()
    if browser is None:
        raise NmpaError(C.BROWSER_ERROR_MESSAGE)
    results: list[dict] = []
    seen: set[str] = set()
    details: dict = {}
    try:
        for scope in SCOPES:
            rows = _open_and_search(browser, search_name, scope, all_pages=True)
            if rows is None:
                logger.warning("🏛️ [NMPA] %s 分类切换失败，放弃本次查询", search_name)
                raise NmpaError(C.BROWSER_ERROR_MESSAGE)
            matches = [r for r in rows if _same_product_name(r["product_name"], search_name)]
            if not matches:
                continue
            groups: dict[str, list[dict]] = {}
            for row in matches:
                key = _variant_key(str(row.get("product_name") or ""), search_name)
                groups.setdefault(key, []).append(row)
            for key, group in groups.items():
                if key in seen:
                    continue
                picked = _pick_origin_candidate(
                    browser, search_name, scope, group,
                    int(getattr(rows, "total", 0) or 0), details,
                )
                if not picked:
                    continue
                candidate, selected_row = picked
                _merge_same_product_specs(
                    browser, search_name, scope, candidate, group, selected_row, details
                )
                results.append(candidate)
                seen.add(key)
                logger.info(
                    "🏛️ [NMPA] %s → 亚型 %s：%s / %s / %s（%s，%s）",
                    search_name, key, candidate.get("product_name"), candidate.get("brand_name"),
                    candidate.get("manufacturer"), candidate.get("scope"),
                    candidate.get("reg_no"),
                )
    except NmpaError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("🏛️ [NMPA] 亚型查询失败 %s: %s", name, exc)
        return []

    for candidate in results:
        variant_name = _core(str(candidate.get("product_name") or "")) or search_name
        if (candidate.get("brand_name") or candidate.get("holder")
                or candidate.get("dosage_form")):
            _write_cache(_cache_path(f"lookup_v4::{variant_name}"), candidate)
    if results:
        _write_cache(cache_path, results)
    return results


def _detail_get(detail: dict, *needles: str) -> str:
    """详情页的键名各版本略有出入（「商品名」/「商品名（中文）」），按关键词取第一个非空值。

    先精确匹配键名，再退回「包含关键词」，避免「规格（中文）」撞到「包装规格（中文）」。
    """
    for needle in needles:
        value = (detail or {}).get(needle)
        if str(value or "").strip():
            return str(value).strip()
    for needle in needles:
        for key, value in (detail or {}).items():
            if needle in str(key) and str(value or "").strip():
                return str(value).strip()
    return ""


def _on_detail_page(browser) -> bool:
    return "search-info" in str(browser.js("location.href") or "")


def _back_to_results(browser, drug_name: str, scope: str) -> bool:
    """点完「详情」回到结果表：history.back() 回不去就重搜一次（详情页没有列表了）。"""
    if not _on_detail_page(browser):
        return True
    for _ in range(2):
        browser.js("history.back()")
        time.sleep(2)
        rows = browser.js("document.querySelectorAll('table tr').length") or 0
        if not _on_detail_page(browser) and isinstance(rows, int) and rows > 1:
            return True
    return bool(_open_and_search(browser, drug_name, scope, all_pages=False))


def _group_by_manufacturer(rows: list[dict]) -> list[dict]:
    """同一家企业常有多个批准文号（不同规格/年份），按生产单位去重，留年份最早那条。"""
    best: dict[str, dict] = {}
    for row in rows or []:
        manufacturer = str(row.get("manufacturer") or "").strip()
        prev = best.get(manufacturer)
        if prev is None or _reg_year(row.get("reg_no")) < _reg_year(prev.get("reg_no")):
            best[manufacturer] = row
    return list(best.values())


@C.with_browser_lock
def list_domestic(drug_name: str, max_details: int = 5) -> dict:
    """「境内生产药品」里该通用名的全部批件，返回 {"total": 企业数, "rows": [详情]}。

    只搜一次，先按生产单位去重拿到**企业总数**（用于「共计 N 家」提示），
    再只对前 max_details 家点「详情」取商品名/剂型/规格/年份（点一次要几秒，不点满全部）。
    """
    name = str(drug_name or "").strip()
    if not name:
        return {"total": 0, "rows": []}
    cache_path = _cache_path(f"domestic4::{name}::{max_details}")
    cached = _read_cache(cache_path)
    if cached:
        return cached
    _ensure_nmpa_available()

    browser = C._get_browser()
    if browser is None:
        raise NmpaError(C.BROWSER_ERROR_MESSAGE)
    out: list[dict] = []
    total = 0
    try:
        rows = None
        for attempt in range(2):
            rows = _open_and_search(browser, name, "境内生产药品")
            if rows is not None:
                break
            logger.warning("🏛️ [NMPA] %s 境内分类切换失败，第 %d 次重试", name, attempt + 1)
        if rows is None:
            raise NmpaError(C.BROWSER_ERROR_MESSAGE)
        if not rows:
            return {"total": 0, "rows": []}
        page_total = int(getattr(rows, "total", 0) or len(rows))
        core = _core(name)
        same = [r for r in rows if _same_product_name(r.get("product_name", ""), name)]
        # 查的是某个剂型名时，原料药（只写通用名）直接排除，省得逐个点详情
        if core != name:
            same = [
                r for r in same
                if _core(str(r.get("product_name") or "")) != str(r.get("product_name") or "").strip()
            ]
        grouped = _group_by_manufacturer(same or rows)
        # 最早的境内企业排前面；原料药详情跳过，继续往后找够 max_details 家。
        grouped.sort(key=lambda r: _reg_year(r.get("reg_no")))
        total = len(grouped)
        if total > max_details:
            logger.info("🏛️ [NMPA] %s 境内共 %d 家企业，本次最多取 %d 家",
                        name, total, max_details)
        details: dict = {}
        for row in grouped:
            if len(out) >= max_details:
                break
            detail = _read_candidate_detail(
                browser, name, "境内生产药品", str(row.get("reg_no") or ""), details
            )
            if not detail:
                continue
            if _detail_is_api(str(row.get("product_name") or ""), detail):
                continue
            # 境内详情页的行标是「商品名 / 剂型 / 规格 / 生产单位 / 批准日期」，
            # 境外页才带「（中文）」后缀，两种都要认；「------」当空值
            brand = _detail_get(detail, "商品名（中文）", "商品名")
            if re.fullmatch(r"[-—－\s]*", brand or ""):
                brand = ""
            out.append({
                "product_name": str(row.get("product_name") or "").strip(),
                "manufacturer": _detail_get(detail, "生产厂商（中文）", "生产单位") or row.get("manufacturer", ""),
                "brand_name": brand,
                "reg_no": row.get("reg_no", ""),
                "code": row.get("code", ""),
                "year": _reg_year(row.get("reg_no")),
                "dosage_form": _detail_get(detail, "剂型（中文）", "剂型"),
                "specification": _detail_get(detail, "规格（中文）", "规格"),
                "reg_category": _detail_get(detail, "注册分类"),
                "approved_date": _detail_get(detail, "发证日期", "批准日期"),
                "scope": "境内生产药品",
            })
    except NmpaError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("🏛️ [NMPA] 境内批件查询失败 %s: %s", name, exc)
    result = {
        "total": total, "rows": out,
        "search_total": int(getattr(rows, "total", 0) or len(rows)) if rows else 0,
    }
    if out:
        _write_cache(cache_path, result)
    return result


def main() -> None:
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(json.dumps(lookup(sys.argv[1] if len(sys.argv) > 1 else "环磷酰胺"),
                     ensure_ascii=False, indent=2))

    if len(sys.argv) > 2 and sys.argv[2] == "--domestic":
        print(json.dumps(list_domestic(sys.argv[1]), ensure_ascii=False, indent=2))

if __name__ == "__main__":
    main()
