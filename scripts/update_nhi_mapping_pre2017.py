# -*- coding: utf-8 -*-
"""把 2000 / 2004 / 2009 三版国家医保药品目录接入编码映射表与字典。

原则：
1. 保留现有 2017–2026 映射表的全部行和取值，只在前两年份列位置插入旧三年。
2. 旧版药名/剂型做与 build_dict 相同的规范化；西药多剂型按凡例归类后拆分。
3. 只用规范化后的「药名＋剂型」精确匹配已有血脉；找不到的旧药单建
   「仅历史版本」行，不做模糊合并、不强行把不同剂型并到现代药名。
4. 执行年不是目录版本年：2009 甲类 2009-12、乙类 2010 年；具体由
   build_dict.execution_for_record 统一处理。

脚本先读原表，内存生成新表；默认只打印统计。确认后加 ``--apply`` 才写回。
写回会先把当前映射表备份到 logs/。
"""
from __future__ import annotations

import argparse
import csv
import shutil
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import build_dict as bd  # noqa: E402


MAP_CSV = ROOT / "data" / "2026_import" / "药品归一映射表.csv"
OLD_YEARS = (2000, 2004, 2009)


def _read_existing(path: Path):
    with path.open(encoding="gb18030", newline="") as handle:
        rows = list(csv.reader(handle))
    header = rows[0]
    years = [int(h[:4]) for h in header[2:] if h[:4].isdigit() and h.endswith("通用名")]
    if any(year in years for year in OLD_YEARS):
        raise SystemExit("映射表已包含 2000/2004/2009 列；本脚本只用于从 2017+ 原表升级，避免重复插入")
    if len(header) != 2 + len(years) * 2 or len(rows[0]) != 2 + len(years) * 2:
        raise SystemExit("现有映射表表头不是预期的「部分,变化类型 + 每年通用名/剂型」")
    return header, years, rows[1:]


def _normalise_old_records(form_alias: dict[str, str]):
    by_year: dict[int, list[dict]] = {}
    for edition, path in bd.catalog_paths(bd.DEFAULT_CATALOG_DIR):
        if edition not in OLD_YEARS:
            continue
        raw, _stats = bd.read_catalog_workbook(path, edition, form_alias)
        normalised = []
        for rec in raw:
            display_raw, form = bd.split_name_form(rec["name"], rec["dosage_form"])
            normalised.append({
                "year": edition,
                "part": "西药" if rec["part"] == "西药" else "中成药",
                "display_name": display_raw,
                "form": form,
                "name_key": bd.normalize_text_key(display_raw),
                "form_key": bd.normalize_text_key(form),
                "raw_name": rec["name"],
                "raw_form": rec["dosage_form"],
            })
        by_year[edition] = normalised
    return by_year


def _old_cell_values(rec: dict) -> tuple[str, str]:
    # 映射表存目录当年的实际名称/剂型；build_dict 读取时会再次做同样的归一。
    return rec["display_name"], rec["form"]


def build_updated_rows():
    header, existing_years, original_rows = _read_existing(MAP_CSV)
    alias = bd.load_form_alias(str(ROOT / "data" / "2026_import"))
    old_by_year = _normalise_old_records(alias)

    # 现有血缘的精确索引（跨所有 2017+ 年份；只认同一部分/规范化药名/规范化剂型）
    exact: dict[tuple[str, str, str], set[int]] = defaultdict(set)
    for index, row in enumerate(original_rows):
        part = row[0]
        for i in range(len(existing_years)):
            name_i, form_i = 2 + i * 2, 3 + i * 2
            if name_i >= len(row) or not row[name_i].strip():
                continue
            exact[(part, bd.normalize_text_key(row[name_i]), bd.normalize_text_key(row[form_i]))].add(index)

    # 每行旧三年：None / [name, form]
    old_values: dict[int, dict[int, tuple[str, str]]] = defaultdict(dict)
    # 先收集候选，再检测「同一条现代血脉的同一年被多个不同旧名同时命中」。
    # 例如原表把 2017 丙戊酸镁、2019 起的丙戊酸钠放在同一行，而 2009 原目录
    # 二者独立存在；这种冲突不能静默选第一条，应把旧记录都放回独立历史行。
    proposals: dict[tuple[int, int], list[dict]] = defaultdict(list)
    new_groups: dict[tuple[str, str, str], dict] = {}
    stats = Counter()
    ambiguous_examples = []
    conflict_examples = []

    for edition in OLD_YEARS:
        for rec in old_by_year[edition]:
            key = (rec["part"], rec["name_key"], rec["form_key"])
            hits = sorted(exact.get(key) or [])
            if len(hits) > 1:
                stats["旧记录命中多个现代血脉_不自动并"] += 1
                if len(ambiguous_examples) < 8:
                    ambiguous_examples.append((edition, rec["raw_name"], rec["raw_form"], hits[:4]))
                hits = []
            if len(hits) == 1:
                proposals[(hits[0], edition)].append(rec)
            else:
                group = new_groups.setdefault(key, {
                    "part": rec["part"], "years": {}, "forms": set(), "names": set(),
                })
                group["years"].setdefault(edition, rec)
                group["forms"].add(rec["form"])
                group["names"].add(rec["display_name"])
                stats[f"{edition}_仅历史版本"] += 1

    for (index, edition), records in sorted(proposals.items()):
        distinct_keys = {
            (rec["name_key"], rec["form_key"]) for rec in records
        }
        if len(distinct_keys) == 1:
            old_values[index][edition] = _old_cell_values(records[0])
            stats[f"{edition}_精确继承现代血脉"] += 1
            continue
        # 同年冲突：全部不并入现代行，各自建历史行。
        stats["同血脉同年不同旧名冲突_改独立历史行"] += 1
        if len(conflict_examples) < 8:
            conflict_examples.append((
                edition, index + 1,
                [(rec["display_name"], rec["form"]) for rec in records],
            ))
        for rec in records:
            key = (rec["part"], rec["name_key"], rec["form_key"])
            group = new_groups.setdefault(key, {
                "part": rec["part"], "years": {}, "forms": set(), "names": set(),
            })
            group["years"].setdefault(edition, rec)
            group["forms"].add(rec["form"])
            group["names"].add(rec["display_name"])
            stats[f"{edition}_冲突改仅历史版本"] += 1

    all_years = list(OLD_YEARS) + existing_years
    new_header = ["部分", "变化类型"]
    for year in all_years:
        new_header.extend([f"{year}通用名", f"{year}剂型"])

    new_rows: list[list[str]] = []
    matched_rows = 0
    for index, old in enumerate(original_rows):
        values = old_values.get(index) or {}
        if values:
            matched_rows += 1
        change = old[1]
        if values:
            old_years_text = "、".join(str(year) for year in sorted(values))
            change = f"更早已见（{old_years_text}）；{change}" if change else f"更早已见（{old_years_text}）"
        out = [old[0], change]
        for year in OLD_YEARS:
            out.extend(values.get(year, ("", "")))
        out.extend(old[2:])
        new_rows.append(out)

    new_history_rows = 0
    for key in sorted(new_groups, key=lambda k: (k[0], k[1], k[2])):
        group = new_groups[key]
        year_labels = "、".join(str(year) for year in sorted(group["years"]))
        out = [group["part"], f"仅历史版本（{year_labels}）"]
        for year in OLD_YEARS:
            rec = group["years"].get(year)
            out.extend(_old_cell_values(rec) if rec else ("", ""))
        out.extend([""] * (len(existing_years) * 2))
        new_rows.append(out)
        new_history_rows += 1

    return {
        "header": new_header, "rows": new_rows, "old_header": header,
        "existing_years": existing_years, "existing_rows": len(original_rows),
        "matched_rows": matched_rows, "new_history_rows": new_history_rows,
        "stats": stats, "by_year": old_by_year,
        "ambiguous_examples": ambiguous_examples, "conflict_examples": conflict_examples,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="确认写回映射表（先自动备份）")
    args = parser.parse_args()
    result = build_updated_rows()

    print("OLD HEADER:", result["old_header"])
    print("NEW HEADER:", result["header"])
    print("EXISTING ROWS:", result["existing_rows"])
    print("MATCHED EXISTING ROWS:", result["matched_rows"])
    print("NEW OLD-ONLY ROWS:", result["new_history_rows"])
    print("NEW TOTAL ROWS:", len(result["rows"]))
    print("STATS:", dict(result["stats"]))
    for edition in OLD_YEARS:
        records = result["by_year"][edition]
        print(f"{edition}: raw normalized rows={len(records)}; part={dict(Counter(r['part'] for r in records))}")
    if result["ambiguous_examples"]:
        print("AMBIGUOUS SAMPLES:", result["ambiguous_examples"])
    if result["conflict_examples"]:
        print("CONFLICT SAMPLES:", result["conflict_examples"])
    samples = [row for row in result["rows"] if any(x in "".join(row[2:8]) for x in ("环磷酰胺", "恩替卡韦", "拉米夫定", "丁苯酞"))]
    print("KEY SAMPLES:")
    for row in samples[:16]:
        print("  ", row[:2], list(zip(result["header"][2:14:2], row[2:14:2], row[3:14:2])))

    if not args.apply:
        print("DRY RUN：未写文件。确认后加 --apply。")
        return
    backup = ROOT / "logs" / f"药品归一映射表_backup_before_pre2017_apply_{datetime.now():%Y%m%d_%H%M%S}.csv"
    backup.parent.mkdir(exist_ok=True)
    shutil.copy2(MAP_CSV, backup)
    tmp = MAP_CSV.with_suffix(".csv.tmp")
    with tmp.open("w", encoding="gb18030", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(result["header"])
        writer.writerows(result["rows"])
    tmp.replace(MAP_CSV)
    print("WROTE:", MAP_CSV, "backup:", backup)


if __name__ == "__main__":
    main()
