# -*- coding: utf-8 -*-
"""按现有设备/检查/治疗字段，回填疾病就诊相关字段。

回填字段：优先就诊医院类型、是否存在特定机构开展、特定机构说明/备注、患者就诊旅程。
只补空字段，保留已有非空值。推断依据引用“确诊所需设备/检查/疾病确诊方式/
主要治疗方式/治疗手术名称”的来源编号。默认 dry-run，--apply 才写库。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import json_repair  # noqa: E402
import llm_client  # noqa: E402
import usage_store  # noqa: E402
from auth import write_audit  # noqa: E402
from db import SessionLocal  # noqa: E402
from disease_schema import FIELD_ATTRS, to_dict  # noqa: E402
from models import Disease, DiseaseDisplaySnapshot  # noqa: E402
from disease_search import _normalise_flag  # noqa: E402

CARE_FIELDS = [
    "优先就诊医院类型",
    "是否存在特定机构开展",
    "特定机构说明/备注",
    "患者就诊旅程",
]
BASIS_FIELDS = (
    "疾病确诊方式",
    "确诊所需设备/检查",
    "主要治疗方式",
    "治疗手术名称",
    "治疗方案",
)
SYSTEM_PROMPT = (
    "你是严谨的医药信息整理助手。只基于用户提供的现有疾病字段进行推断，"
    "不得编造具体医院名单或资料未支持的事实。最终只输出一个 JSON 对象，不要 Markdown。"
)
USER_PROMPT = """疾病名称：{name}

请根据下面已有的疾病字段，生成这 4 个字段：
1. 优先就诊医院类型：只写医院等级/类型短列表，不写科室、环节、设备、括号解释或长说明；多个用全角分号分隔。
2. 是否存在特定机构开展：只能是 "是"、"否" 或 ""；判断该病确诊/治疗是否只能在具备特定设备、资质或专病中心的机构开展。
3. 特定机构说明/备注：写明必要的设备、资质、医院等级限制（如“通常需三级医院或具备相应设备与病理科的专科医院”）。
4. 患者就诊旅程：只写“具体医院名称+环节”的极短句，格式如“××医院确诊、手术、治疗，××医院随访”。只能使用下方已有字段中明确出现的具体医院名称；没有具体医院名称或对应环节就留空。

要求：
- “优先就诊医院类型”“是否存在特定机构开展”“特定机构说明/备注”必须与下方字段里的设备、检查、确诊方式、治疗方式、手术名称一致；原文没有直接写医院等级时，可按设备/检查/手术/综合治疗的复杂度推断，并使用“通常/建议/具备相应条件”等措辞；推断内容不要写进“患者就诊旅程”。
- “患者就诊旅程”不得用医院等级/类型代替具体医院名称；只使用下方已有字段明确写出的具体医院名称及其承担环节，没有就留空，不要推测或编造医院名称、名单和环节。
- 需要组织病理/活检/免疫组化/分子或基因检测、影像引导穿刺、MRI/PET-CT/ECT、放疗、移植或复杂手术等条件者，通常为三级医院或具备相应设备与资质的专科医院。
- 常规影像（超声/X线/CT）、肺功能、常规化验、稳定期随访等可在二级及以上医院或基层医疗机构完成；初筛、转诊、健康管理、稳定期随访可在乡镇卫生院/社区完成。
- 二级医院差异大：只有具备相应设备、病理和手术条件时才承担相应环节，不要写成所有二级医院都能做或都不能做。
- 乡镇卫生院/社区只写初筛、转诊、健康管理、稳定期随访；不要替它们安排超声/X线/CT/MRI/病理等设备检查（除非资料明确写明基层具备）。
- “优先就诊医院类型”要覆盖诊疗全程实际涉及的层级，且只写医院等级/类型短列表：需要复杂诊断/治疗的通常写三级医院或相应专科医院；具备相应设备、病理、手术条件的二级医院可承担部分环节；初筛/稳定期随访可在基层。
- 不得编造具体医院名称或名单；资料原文如已写明医院等级/机构限制，优先遵循原文。
- 已有的字段值供参考；本次只补空字段，已有非空值的字段不要改写。

已有字段（可能已包含部分这 4 个字段，仅供参考）：
{context}

只输出如下 JSON：
{{
  "优先就诊医院类型": "...",
  "是否存在特定机构开展": "是/否/",
  "特定机构说明/备注": "...",
  "患者就诊旅程": "...",
  "basis": "一句话说明推断依据"
}}"""


def _context(fields: dict) -> str:
    parts = []
    for header in (*CARE_FIELDS, *BASIS_FIELDS):
        value = str(fields.get(header) or "").strip()
        if not value:
            value = "（空）"
        if len(value) > 5000:
            value = value[:5000] + "…（截断）"
        parts.append(f"【{header}】\n{value}")
    return "\n\n".join(parts)


def _basis_sources(snapshot_raw: str | None) -> list[str]:
    if not snapshot_raw:
        return []
    try:
        snapshot = json.loads(snapshot_raw)
    except (TypeError, ValueError):
        return []
    field_sources = snapshot.get("field_sources") if isinstance(snapshot, dict) else None
    if not isinstance(field_sources, dict):
        return []
    result: list[str] = []
    for header in ("确诊所需设备/检查", "疾病确诊方式", "主要治疗方式", "治疗手术名称"):
        for sid in field_sources.get(header) or []:
            sid = str(sid)
            if sid and sid not in result:
                result.append(sid)
    return result


def _generate(name: str, fields: dict) -> dict:
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": USER_PROMPT.format(name=name, context=_context(fields))},
    ]
    scene_token = usage_store.set_scene("disease")
    try:
        result = llm_client.chat(
            messages,
            stage="disease_care_backfill",
            json_mode=True,
            timeout=120,
            temperature=0.0,
            max_tokens=1800,
            max_attempts=1,
            raise_on_error=True,
        )
    finally:
        usage_store.reset_scene(scene_token)
    text = str(getattr(result, "text", "") or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
    parsed = json_repair.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("模型返回不是 JSON 对象")
    return parsed


def main_cli():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="写入数据库（默认只 dry-run）")
    parser.add_argument("--ids", default="", help="逗号分隔的疾病ID，例如 D0001,D0002,D0003")
    args = parser.parse_args()
    ids = [item.strip() for item in args.ids.split(",") if item.strip()]

    with SessionLocal() as session:
        query = session.query(Disease)
        if ids:
            query = query.filter(Disease.disease_id.in_(ids))
        rows = query.order_by(Disease.disease_id).all()
        for row in rows:
            fields = to_dict(row)
            missing = [header for header in CARE_FIELDS if not str(fields.get(header) or "").strip()]
            if not missing:
                print(f"{row.disease_id} {row.disease_name}: 4 个字段均已有值，跳过")
                continue
            snapshot = session.get(DiseaseDisplaySnapshot, row.disease_id)
            basis_sources = _basis_sources(snapshot.snapshot_json if snapshot else None)
            try:
                generated = _generate(row.disease_name, fields)
            except Exception as exc:  # noqa: BLE001
                print(f"{row.disease_id} {row.disease_name}: 生成失败：{exc}")
                continue
            print(f"\n== {row.disease_id} {row.disease_name} ==")
            print("basis:", generated.get("basis") or "")
            planned: dict[str, str] = {}
            for header in missing:
                value = str(generated.get(header) or "").strip()
                if header == "是否存在特定机构开展":
                    value = _normalise_flag(value)
                if not value:
                    print(f"  [留空] {header}")
                    continue
                planned[header] = value[:4000]
                print(f"  [{header}] {planned[header]}")
            if not planned:
                continue
            if not args.apply:
                print("  (dry-run，未写入)")
                continue
            for header, value in planned.items():
                setattr(row, FIELD_ATTRS[header], value)
            row.updated_time = datetime.now()
            row.updated_by = "system:care_backfill"
            if snapshot is not None:
                try:
                    snapshot_data = json.loads(snapshot.snapshot_json or "{}")
                except (TypeError, ValueError):
                    snapshot_data = {}
                if isinstance(snapshot_data, dict):
                    field_sources = snapshot_data.get("field_sources")
                    if not isinstance(field_sources, dict):
                        field_sources = {}
                        snapshot_data["field_sources"] = field_sources
                    if basis_sources:
                        for header in planned:
                            field_sources[header] = list(basis_sources)
                    snapshot.snapshot_json = json.dumps(snapshot_data, ensure_ascii=False)
                    snapshot.updated_at = datetime.now()
                    session.add(snapshot)
            session.commit()
            write_audit(
                "disease_care_backfill",
                username="system_care_backfill",
                role="system",
                resource_type="disease",
                resource_id=row.disease_id,
                row_count=1,
                before={header: fields.get(header) or "" for header in planned},
                after=planned,
                extra={"basis": generated.get("basis") or "", "basis_sources": basis_sources},
                message=f"按设备/治疗字段回填就诊信息：{row.disease_name}",
            )
            print("  ✓ 已写入")
    if not args.apply:
        print("\n以上为 dry-run；确认无误后加 --apply 写入（写入前先备份数据库）。")


if __name__ == "__main__":
    main_cli()
