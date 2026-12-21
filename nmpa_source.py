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


class NmpaRows(list):
    """结果行；total 是 NMPA 页面显示的批准文号/记录总数（不是当前页条数）。"""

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


def _same_product_name(product_name: str, name: str) -> bool:
    """「注射用奥马珠单抗α」也要算「注射用奥马珠单抗」的条目（α 是生物类似药的命名后缀）。

    只有差出来的是希腊字母才认；「注射用异环磷酰胺」不会被当成「环磷酰胺」。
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
    return bool(rest) and re.fullmatch(r"[α-ωΑ-Ω]+", rest) is not None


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


def _open_and_search(browser, drug_name: str, scope: str) -> list[dict] | None:
    """打开检索页 → 切到指定数据分类 → 输入药名 → 返回结果行。"""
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
    if not ready:
        logger.warning("🏛️ [NMPA] 检索页没有加载出产品名称输入框")
        return None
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
    raw = browser.js(
        """JSON.stringify((function(){
            var all=[...document.querySelectorAll('table tr')]
                .map(tr=>[...tr.querySelectorAll('th,td')].map(td=>(td.innerText||'').trim()))
                .filter(cells=>cells.length>=4);
            var header=all.find(cells=>cells.some(x=>x.includes('序号'))
                && cells.some(x=>x.includes('批准文号')||x.includes('注册证号'))) || [];
            var rows=all.filter(cells=>/^\\d+$/.test(cells[0]||''));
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
    page_total = len(out)
    try:
        page_text = str(browser.js("document.body.innerText") or "")
        match = re.search(r"共\s*(\d+)\s*条", page_text)
        if match:
            page_total = int(match.group(1))
    except Exception:  # noqa: BLE001
        pass
    result = NmpaRows(out)
    result.total = page_total
    return result


def _read_detail(browser, reg_no: str) -> dict:
    """点开**这一行（按注册证号定位）**的「详情」，解析键值表。

    同一个药名有 5 条记录（不同年份/持证人），按药名找会点到第一条，
    必须按注册证号点，否则商品名和厂家会张冠李戴。
    """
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
        return {}
    for _ in range(12):
        time.sleep(1)
        if "search-info" in str(browser.js("location.href") or ""):
            break
    time.sleep(2)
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


@C.with_browser_lock
def lookup(drug_name: str) -> dict | None:
    """查官方数据：境外生产优先，其次境内。返回商品名/持有人/剂型/规格/来源分类。

    境外生产药品 = 进口原研（用户口径）；境内生产药品 = 国产（原研或仿制，不在这里判定）。
    """
    name = str(drug_name or "").strip()
    if not name:
        return None
    cache_path = _cache_path(name)
    cached = _read_cache(cache_path)
    if cached:
        return cached

    browser = C._get_browser()
    if browser is None:
        raise NmpaError(C.BROWSER_ERROR_MESSAGE)
    result = None
    try:
        for scope in SCOPES:
            rows = _open_and_search(browser, name, scope)
            if rows is None:
                # 分类都切不过去 = 这次查询本身不可信，直接放弃，绝不拿境内冒充境外
                logger.warning("🏛️ [NMPA] %s 分类切换失败，放弃本次查询", name)
                raise NmpaError(C.BROWSER_ERROR_MESSAGE)
            core = _core(name)
            matches = [r for r in rows if _same_product_name(r["product_name"], name)]
            # 「时间最早」= 注册证号里的年份最小（HJ20140149 → 2014 是原研进口那条）
            matches.sort(key=lambda r: _reg_year(r.get("reg_no")))
            match = matches[0] if matches else None
            if not match:
                continue
            detail = _read_detail(browser, match["reg_no"])
            if not (_detail_get(detail, "商品名（中文）", "商品名")
                    or _detail_get(detail, "上市许可持有人中文名称", "上市许可持有人英文名称", "上市许可持有人")
                    or _detail_get(detail, "生产厂商（中文）", "生产厂商（英文）", "生产单位")):
                # 实测详情页偶发解析全空（第一次全空、重开再点就正常），重试一次
                logger.warning("🏛️ [NMPA] %s 详情解析为空，重试一次", name)
                if _open_and_search(browser, name, scope):
                    detail = _read_detail(browser, match["reg_no"])
            result = {
                "found": True,
                "scope": scope,
                "search_total": int(getattr(rows, "total", 0) or 0),
                "reg_no": match["reg_no"],
                "product_name": match["product_name"],
                "brand_name": _detail_get(detail, "商品名（中文）", "商品名"),
                "holder": _detail_get(detail, "上市许可持有人中文名称", "上市许可持有人英文名称", "上市许可持有人"),
                "manufacturer": _detail_get(detail, "生产厂商（中文）", "生产厂商（英文）", "生产单位"),
                "dosage_form": _detail_get(detail, "剂型（中文）", "剂型"),
                "specification": _detail_get(detail, "规格（中文）", "规格"),
                "country": _detail_get(detail, "厂商国家/地区（中文）", "厂商国家/地区（英文）"),
                "approved_date": _detail_get(detail, "发证日期", "批准日期"),
            }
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
        logger.info("🏛️ [NMPA] %s → %s / %s（%s）", name, result["brand_name"],
                    result["holder"], result["scope"])
    return result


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
    return bool(_open_and_search(browser, drug_name, scope))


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
def list_domestic(drug_name: str, max_details: int = 5, skip_if_over: int | None = None) -> dict:
    """「境内生产药品」里该通用名的全部批件，返回 {"total": 企业数, "rows": [详情]}。

    只搜一次，先按生产单位去重拿到**企业总数**（用于「共计 N 家」提示），
    再只对前 max_details 家点「详情」取商品名/剂型/规格/年份（点一次要几秒，不点满全部）。
    """
    name = str(drug_name or "").strip()
    if not name:
        return {"total": 0, "rows": []}
    cache_path = _cache_path(
        f"domestic2::{name}::{max_details}"
        + (f"::skip{skip_if_over}" if skip_if_over is not None else "")
    )
    cached = _read_cache(cache_path)
    if cached:
        return cached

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
        if skip_if_over is not None and page_total > skip_if_over:
            logger.info("🏛️ [NMPA] %s 境内共 %d 条，超过 %d，按规则跳过境内列表",
                        name, page_total, skip_if_over)
            result = {"total": page_total, "rows": [], "search_total": page_total}
            _write_cache(cache_path, result)
            return result
        core = _core(name)
        same = [r for r in rows if _same_product_name(r.get("product_name", ""), name)]
        grouped = _group_by_manufacturer(same or rows)
        # 最早的境内企业排前面，既用于“境内最早=原研”的判断，也保证
        # 受限的 max_details 里不会漏掉最早那家。
        grouped.sort(key=lambda r: _reg_year(r.get("reg_no")))
        total = len(grouped)
        if total > max_details:
            logger.info("🏛️ [NMPA] %s 境内共 %d 家企业，本次只取前 %d 家",
                        name, total, max_details)
        for row in grouped[:max_details]:
            detail = _read_detail(browser, row["reg_no"])
            # 境内详情页的行标是「商品名 / 剂型 / 规格 / 生产单位 / 批准日期」，
            # 境外页才带「（中文）」后缀，两种都要认；「------」当空值
            brand = _detail_get(detail, "商品名（中文）", "商品名")
            if re.fullmatch(r"[-—－\s]*", brand or ""):
                brand = ""
            out.append({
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
            if not _back_to_results(browser, name, "境内生产药品"):
                logger.warning("🏛️ [NMPA] %s 回不到结果页，剩余企业详情跳过", name)
                break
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
