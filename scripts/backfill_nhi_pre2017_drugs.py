# -*- coding: utf-8 -*-
"""用新医保字典回填现有 drugs 的药品进医保时间（及对应已进入状态年份）。

只处理本次已核实会更早的 21 条：drug_insurance_date 由旧值提前到按新字典
算出的日期。若原 insurance_status_text 是“YYYY年进入…”这种已纳入状态，
把年份同步为新的执行年，保留是否进入和（基本医保/商保创新药）后缀；
不在这里重算全部适应症的限定支付范围匹配，以免把其他未核实的行误改。

默认 dry-run；--apply 前先用 SQLite backup() 备份数据库。
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sqlite3
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
import main  # noqa: E402
from db import SessionLocal  # noqa: E402
from models import Drug  # noqa: E402


DB_PATH = ROOT / "drug_agent.db"


def planned_changes(rows):
    changes = []
    for row in rows:
        matched = main._match_nhi(row.generic_name or "", row.dosage_form or "")
        if not matched:
            continue
        new_date = main._clamp_drug_insurance_date(row.china_approval_date or "", matched)
        old_date = row.drug_insurance_date or ""
        if not new_date or new_date == old_date:
            continue
        old_status = row.insurance_status_text or ""
        new_status = old_status
        if "进入" in old_status and "退出" not in old_status and new_date[:4].isdigit():
            new_status = f"{new_date[:4]}年" + old_status[5:]
        changes.append({
            "id": row.id, "generic_name": row.generic_name, "dosage_form": row.dosage_form,
            "china_approval_date": row.china_approval_date,
            "old_date": old_date, "new_date": new_date,
            "old_status": old_status, "new_status": new_status,
            "new_first_year": matched.get("first_year", ""),
        })
    return changes


def main_cli():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with SessionLocal() as session:
        rows = session.query(Drug).filter(Drug.is_deleted == False).order_by(Drug.id).all()  # noqa: E712
        changes = planned_changes(rows)
        print("需提前药品进医保时间:", len(changes))
        for item in changes:
            print(" ", item)
        if not args.apply:
            print("DRY RUN，未写数据库")
            return
        backup = ROOT / "logs" / f"drug_agent_backup_before_nhi_pre2017_backfill_{dt.datetime.now():%Y%m%d_%H%M%S}.db"
        backup.parent.mkdir(exist_ok=True)
        src = sqlite3.connect(DB_PATH)
        dst = sqlite3.connect(backup)
        src.backup(dst)
        dst.close()
        src.close()
        print("已备份:", backup)
        by_id = {row.id: row for row in rows}
        for item in changes:
            row = by_id[item["id"]]
            row.drug_insurance_date = item["new_date"]
            if row.insurance_status_text != item["new_status"]:
                row.insurance_status_text = item["new_status"]
        session.commit()
        print("已更新", len(changes), "行")


if __name__ == "__main__":
    main_cli()
