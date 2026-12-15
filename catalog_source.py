"""《中国上市药品目录集》（CDE 化学药品目录集）：拿**官方批准日期**。

为什么需要：NMPA 数据查询只列当前有效证，证号年份是「换发年」（来曲唑 H20140149
却是 2001-07-20 批的）；目录集里有真正的批准日期，还标了「参比制剂=是」，可以认定原研。

用法：
    python catalog_source.py 来曲唑片
    >>> {"approve_date": "2001-07-20", "reg_no": "H20140149", "is_reference": True, ...}
"""
from __future__ import annotations

import json
import logging
import re
import time

import cde_source as C

logger = logging.getLogger(__name__)

PAGE = "https://www.cde.org.cn/hymlj/listpage/9cd8db3b7530c6fa0c86485e563f93c7"


def _rows(browser, generic_name: str, brand: str = "") -> list[dict]:
    browser.call("Page.navigate", url=PAGE)
    time.sleep(8)
    browser.js(
        """(function(){
            var i=document.querySelector('#ypmc');
            if(!i) return 'no-input';
            i.focus(); i.value='%s';
            i.dispatchEvent(new Event('input',{bubbles:true}));
            var b=document.querySelector('#spm');
            if(b && '%s'){ b.value='%s'; b.dispatchEvent(new Event('input',{bubbles:true})); }
            var btn=[...document.querySelectorAll('button,a,input[type=button]')]
                .find(x=>/查\\s*询/.test(x.innerText||x.value||''));
            if(btn) btn.click();
            return 'ok';
        })()""" % (str(generic_name).replace("'", ""), str(brand).replace("'", ""),
                   str(brand).replace("'", ""))
    )
    time.sleep(7)
    raw = browser.js(
        """JSON.stringify([...document.querySelectorAll('table tr')]
            .map(tr=>[...tr.querySelectorAll('td')].map(td=>(td.innerText||'').trim()))
            .filter(c=>c.length>=8))"""
    )
    try:
        cells = json.loads(raw or "[]")
    except Exception:  # noqa: BLE001
        return []
    out = []
    for row in cells:
        if not re.match(r"^\d+$", row[0] or ""):
            continue
        out.append({
            "reg_no": row[1], "name": row[2], "form": row[3], "spec": row[4],
            "is_reference": row[5] == "是", "approve_date": row[6],
            "manufacturer": row[7], "holder": row[8] if len(row) > 8 else "",
        })
    return out


def lookup(generic_name: str, brand: str = "") -> dict | None:
    """查这个药的批准日期：优先「参比制剂=是」（原研），其次取最早的一条。"""
    name = str(generic_name or "").strip()
    if not name or not str(brand or "").strip():
        # 没有商品名就别查：一堆同名仿制药里最早的，未必是这个药的
        logger.info("📗 [目录集] 没有商品名，跳过 %s", name)
        return None
    browser = C._get_browser()
    if browser is None:
        return None
    try:
        rows = _rows(browser, name, brand)
    except Exception as exc:  # noqa: BLE001
        logger.warning("📗 [目录集] 查询失败 %s: %s", name, exc)
        rows = []
    if not rows:
        return None
    dated = [r for r in rows if re.match(r"^\d{4}-\d{2}-\d{2}$", r.get("approve_date") or "")]
    # 只认「参比制剂=是」那条（原研）；认不出来就当没有，别拿仿制药的日期充数
    reference = [r for r in dated if r.get("is_reference")]
    if not reference:
        logger.info("📗 [目录集] %s 没找到参比制剂记录，不使用", name)
        return None
    best = min(reference, key=lambda r: r["approve_date"])
    logger.info("📗 [目录集] %s → %s（%s，参比制剂=%s）", name, best["approve_date"],
                best["reg_no"], "是" if best["is_reference"] else "否")
    return best


def main() -> None:
    import sys

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(json.dumps(lookup(sys.argv[1] if len(sys.argv) > 1 else "来曲唑片"),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
