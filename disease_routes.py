"""疾病信息查询、维护、导入导出接口。

接口统一使用 /diseases 前缀；读操作登录即可，写操作仅管理员。
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import unicodedata
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from auth import actor_snapshot, require_admin, require_user, write_audit
from config import THINK_MODEL
from db import get_db
from disease_atlas import DiseaseAtlasError, generate_disease_atlas
from disease_search import DiseaseSearchError, run_disease_search
from disease_schema import (
    EPIDEMIOLOGY_HEADERS,
    HEADERS,
    canonical_header,
    clean_payload,
    export_row,
    next_disease_id,
    to_dict,
)
from models import Disease, DiseaseDisplaySnapshot

logger = logging.getLogger(__name__)
router = APIRouter(tags=["diseases"])

XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MAX_IMPORT_ROWS = 5000
DISPLAY_SNAPSHOT_KEYS = {
    "field_sources", "field_variants", "epidemiology", "code_match",
    "sources", "warnings", "filled_count", "elapsed_ms", "generated_at", "model",
    "refresh_changes", "completeness_audit", "atlas_records",
}
REFRESH_CHANGE_EXCLUDED = {"疾病ID", "审核状态", "备注", "更新时间"}
REFRESH_SCHEMA_VERSION = 2
ATLAS_MAX_BYTES = 2 * 1024 * 1024
ATLAS_MAX_DEPTH = 20
ATLAS_MAX_NODES = 2000
ATLAS_MAX_LABEL = 200
ATLAS_MAX_PCT = 100
ATLAS_MAX_DETAIL = 5000


def _split_values(value) -> list[str]:
    return [part.strip() for part in re.split(r"[;；,，、\r\n]+", str(value or "")) if part.strip()]


def _exact_name_key(value) -> str:
    """在库精确匹配用：全半角统一、忽略大小写和空白。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).lower()


def _disease_lookup_keys(row: Disease) -> set[str]:
    values = [row.disease_name, row.disease_code]
    values.extend(_split_values(row.aliases))
    values.extend(_split_values(row.abbreviation))
    return {key for key in (_exact_name_key(value) for value in values) if key}


def _exact_library_matches(db: Session, name: str) -> list[Disease]:
    key = _exact_name_key(name)
    if not key:
        return []
    rows = db.query(Disease).order_by(Disease.updated_time.desc(), Disease.disease_id.asc()).all()
    return [row for row in rows if key in _disease_lookup_keys(row)]


def _format_db_time(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""


def _refresh_value_text(value: object) -> str:
    return "" if value is None else str(value).strip()


def _normalize_epidemiology_rows(rows: object) -> list[tuple[str, ...]]:
    if not isinstance(rows, list):
        return []
    normalized: list[tuple[str, ...]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        normalized.append(tuple(_refresh_value_text(row.get(header)) for header in EPIDEMIOLOGY_HEADERS))
    return normalized


def _source_identity(source: dict) -> str:
    return str(source.get("url") or "").strip().rstrip("/")


def _normalize_match_text(value: object) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def _parse_source_date(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    match = re.match(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if not match:
        match = re.match(r"^(\d{4})(\d{2})(\d{2})$", text)
    if not match:
        return None
    try:
        return datetime(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _source_brief(source: dict, status: str, reason: str = "") -> dict:
    return {
        "id": str(source.get("id") or ""),
        "title": str(source.get("title") or ""),
        "url": str(source.get("url") or ""),
        "date": str(source.get("date") or ""),
        "status": status,
        "reason": reason,
    }


def _build_refresh_changes(
    before: dict,
    after: dict,
    refreshed_at: datetime | None = None,
    *,
    result: dict | None = None,
    old_payload: dict | None = None,
    previous_checked_at: datetime | None = None,
) -> dict:
    """刷新差异：只有新增/更新来源支持的新增变体行才叫来源更新。

    字段值和来源内容的变化仍完整保留在 changed_fields/changes 供追溯；
    variant_updates 是按来源逐条文本判定的更新，不接受“同源重抽差异”。
    """
    changed_fields: list[str] = []
    changes: dict[str, dict] = {}
    for header in HEADERS:
        if header in REFRESH_CHANGE_EXCLUDED:
            continue
        old_text = _refresh_value_text(before.get(header))
        new_text = _refresh_value_text(after.get(header))
        if old_text == new_text:
            continue
        if not old_text:
            change_type = "added"
        elif not new_text:
            change_type = "removed"
        else:
            change_type = "changed"
        changed_fields.append(header)
        changes[header] = {"type": change_type, "old": old_text}

    result = result if isinstance(result, dict) else {}
    old_payload = old_payload if isinstance(old_payload, dict) else {}
    new_sources = result.get("sources") if isinstance(result.get("sources"), list) else []
    old_sources = old_payload.get("sources") if isinstance(old_payload.get("sources"), list) else []
    old_by_url = {
        _source_identity(source): source for source in old_sources
        if isinstance(source, dict) and _source_identity(source)
    }
    if previous_checked_at is None:
        previous_checked_at = _parse_source_date(old_payload.get("generated_at"))
    source_statuses: dict[str, str] = {}
    source_changes: dict[str, object] = {"new": [], "updated": [], "removed": [], "unchanged_count": 0}
    new_source_by_id: dict[str, dict] = {}
    for source in new_sources:
        if not isinstance(source, dict):
            continue
        source_id = str(source.get("id") or "")
        url = _source_identity(source)
        old_source = old_by_url.get(url) if url else None
        new_source_by_id[source_id] = source
        if old_source is None:
            source_date = _parse_source_date(source.get("date"))
            if source_date and previous_checked_at and source_date.date() >= previous_checked_at.date():
                status, reason = "new_source_recent", "source_date_is_new"
            elif source_date:
                status, reason = "new_source_older", "source_date_older_than_last_check"
            else:
                status, reason = "new_source_undated", "source_date_unknown"
            source_changes["new"].append(_source_brief(source, status, reason))
        else:
            old_hash = str(old_source.get("content_hash") or "")
            new_hash = str(source.get("content_hash") or "")
            old_date = _parse_source_date(old_source.get("date"))
            new_date = _parse_source_date(source.get("date"))
            if old_hash and new_hash and old_hash != new_hash:
                status, reason = "source_updated", "content_hash_changed"
            elif old_date and new_date and new_date > old_date:
                status, reason = "source_updated", "source_date_advanced"
            else:
                status, reason = "unchanged", ""
            if status == "source_updated":
                source_changes["updated"].append(_source_brief(source, status, reason))
            else:
                source_changes["unchanged_count"] = int(source_changes["unchanged_count"]) + 1
        source_statuses[source_id] = status
    new_urls = {_source_identity(source) for source in new_sources if isinstance(source, dict)}
    for old_source in old_sources:
        if isinstance(old_source, dict) and _source_identity(old_source) not in new_urls:
            source_changes["removed"].append(_source_brief(old_source, "removed", "not_in_current_search"))

    fresh_ids = {
        source_id for source_id, status in source_statuses.items()
        if status in ("source_updated", "new_source_recent")
    }

    old_fields = old_payload.get("fields") if isinstance(old_payload.get("fields"), dict) else {}
    old_variants = old_payload.get("field_variants") if isinstance(old_payload.get("field_variants"), dict) else {}
    new_variants = result.get("field_variants") if isinstance(result.get("field_variants"), dict) else {}
    variant_updates: list[dict] = []
    for field, variants in new_variants.items():
        if not isinstance(variants, list):
            continue
        old_texts = {
            _normalize_match_text(item.get("text"))
            for item in (old_variants.get(field) or [])
            if isinstance(item, dict)
        }
        old_field_text = _normalize_match_text(old_fields.get(field) or before.get(field) or "")
        for index, variant in enumerate(variants):
            if not isinstance(variant, dict):
                continue
            text = str(variant.get("text") or "")
            norm_text = _normalize_match_text(text)
            if not norm_text:
                continue
            source_ids = [str(item) for item in (variant.get("sources") or []) if str(item)]
            fresh_sources = [sid for sid in source_ids if sid in fresh_ids]
            if not fresh_sources:
                continue
            if norm_text in old_texts or (old_field_text and norm_text in old_field_text):
                continue
            fresh_details = []
            for sid in fresh_sources:
                source = new_source_by_id.get(sid) or {}
                fresh_details.append({
                    "id": sid,
                    "status": source_statuses.get(sid, ""),
                    "date": str(source.get("date") or ""),
                    "title": str(source.get("title") or ""),
                    "url": str(source.get("url") or ""),
                })
            variant_updates.append({
                "field": field,
                "variant_index": index,
                "text": text,
                "sources": source_ids,
                "fresh_sources": fresh_details,
                "reason": fresh_details[0]["status"] if fresh_details else "",
            })

    field_updates: list[dict] = []
    new_field_sources = result.get("field_sources") if isinstance(result.get("field_sources"), dict) else {}
    new_fields = result.get("fields") if isinstance(result.get("fields"), dict) else {}
    for header in HEADERS:
        if header in REFRESH_CHANGE_EXCLUDED or header in new_variants:
            continue
        old_value = _normalize_match_text(old_fields.get(header) or before.get(header) or "")
        new_value = _normalize_match_text(new_fields.get(header) or after.get(header) or "")
        if not new_value or old_value == new_value:
            continue
        source_ids = [str(item) for item in (new_field_sources.get(header) or []) if str(item)]
        fresh_sources = [sid for sid in source_ids if sid in fresh_ids]
        if fresh_sources:
            field_updates.append({
                "field": header,
                "sources": fresh_sources,
                "fresh_sources": [
                    {"id": sid, "status": source_statuses.get(sid, ""), "date": str((new_source_by_id.get(sid) or {}).get("date") or "")}
                    for sid in fresh_sources
                ],
            })

    old_stats = _normalize_epidemiology_rows(old_payload.get("epidemiology"))
    new_stats = _normalize_epidemiology_rows(result.get("epidemiology"))
    statistics_changed = bool(old_stats) and old_stats != new_stats
    stats_fresh_ids: list[str] = []
    if statistics_changed:
        for row in (result.get("epidemiology") or []):
            if not isinstance(row, dict):
                continue
            for sid in (row.get("source_ids") or []):
                if str(sid) in fresh_ids and str(sid) not in stats_fresh_ids:
                    stats_fresh_ids.append(str(sid))
    statistics_update = bool(stats_fresh_ids)
    return {
        "schema_version": REFRESH_SCHEMA_VERSION,
        "refreshed_at": _format_db_time(refreshed_at),
        "changed_fields": changed_fields,
        "count": len(changed_fields),
        "changes": changes,
        "source_changes": source_changes,
        "variant_updates": variant_updates,
        "field_updates": field_updates,
        "statistics_changed": statistics_changed,
        "statistics_update": statistics_update,
        "statistics_fresh_sources": stats_fresh_ids,
        "has_source_updates": bool(variant_updates or field_updates or statistics_update),
    }


def _clear_refresh_changes(db: Session, disease_id: str) -> None:
    """手工编辑或导入覆盖字段后，清掉不再对应当前值的刷新标记。"""
    snapshot = db.get(DiseaseDisplaySnapshot, disease_id)
    if snapshot is None:
        return
    try:
        parsed = json.loads(snapshot.snapshot_json or "{}")
    except (TypeError, ValueError):
        return
    if not isinstance(parsed, dict) or "refresh_changes" not in parsed:
        return
    parsed.pop("refresh_changes", None)
    snapshot.snapshot_json = json.dumps(parsed, ensure_ascii=False)
    snapshot.updated_at = datetime.now()
    db.add(snapshot)


def _snapshot_meta_by_ids(db: Session, ids: list[str]) -> dict[str, DiseaseDisplaySnapshot]:
    if not ids:
        return {}
    rows = db.query(DiseaseDisplaySnapshot).filter(DiseaseDisplaySnapshot.disease_id.in_(ids)).all()
    return {row.disease_id: row for row in rows}


def _library_item(row: Disease, snapshot: DiseaseDisplaySnapshot | None = None) -> dict:
    item = to_dict(row)
    if snapshot is not None and snapshot.refreshed_at:
        item["refreshed_at"] = _format_db_time(snapshot.refreshed_at)
    return item


def _clean_display_snapshot(raw: object, fields: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("display_snapshot 必须是对象")
    snapshot = {key: raw[key] for key in DISPLAY_SNAPSHOT_KEYS if key in raw}
    snapshot["fields"] = dict(fields)
    try:
        size = len(json.dumps(snapshot, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise ValueError("display_snapshot 不是可保存的 JSON") from exc
    if size > 8 * 1024 * 1024:
        raise ValueError("display_snapshot 太大")
    return snapshot


def _store_display_snapshot(
    db: Session, disease_id: str, raw: object, fields: dict, refreshed_at: datetime | None = None,
) -> None:
    snapshot = _clean_display_snapshot(raw, fields)
    row = db.get(DiseaseDisplaySnapshot, disease_id)
    now = datetime.now()
    if row is None:
        row = DiseaseDisplaySnapshot(disease_id=disease_id, created_at=now)
    row.snapshot_json = json.dumps(snapshot, ensure_ascii=False)
    row.refreshed_at = refreshed_at
    row.updated_at = now
    db.add(row)


def _snapshot_from_result(result: dict) -> dict:
    return {key: result.get(key) for key in DISPLAY_SNAPSHOT_KEYS if key in result}


def _atlas_cell_text(value, multiline: bool = False) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if multiline:
        return text
    return re.sub(r"\s+", " ", text).strip()


def _clean_atlas_tree(raw: object) -> dict:
    """校验并清洗图谱树（只保留 label/detail/pct/children）。"""
    if not isinstance(raw, dict):
        raise ValueError("图谱数据格式不正确")
    branches = raw.get("branches")
    if not isinstance(branches, list) or not branches:
        raise ValueError("图谱至少需要一个节点")
    counter = {"nodes": 0}

    def clean_node(item: object, depth: int) -> dict:
        if depth > ATLAS_MAX_DEPTH:
            raise ValueError("图谱层级过深（最多 20 层）")
        if not isinstance(item, dict):
            raise ValueError("图谱节点格式不正确")
        label = _atlas_cell_text(item.get("label"))
        if not label:
            raise ValueError("图谱节点名称不能为空")
        if len(label) > ATLAS_MAX_LABEL:
            raise ValueError(f"图谱节点名称过长（最多 {ATLAS_MAX_LABEL} 字）")
        counter["nodes"] += 1
        if counter["nodes"] > ATLAS_MAX_NODES:
            raise ValueError(f"图谱节点过多（最多 {ATLAS_MAX_NODES} 个）")
        detail = _atlas_cell_text(item.get("detail"), multiline=True)
        pct = _atlas_cell_text(item.get("pct"))
        if len(pct) > ATLAS_MAX_PCT:
            raise ValueError("图谱占比文字过长")
        if len(detail) > ATLAS_MAX_DETAIL:
            raise ValueError("图谱说明文字过长")
        children_raw = item.get("children") or []
        if not isinstance(children_raw, list):
            raise ValueError("图谱子节点格式不正确")
        if len(children_raw) > 500:
            raise ValueError("单个节点的子节点过多")
        children = [clean_node(child, depth + 1) for child in children_raw]
        return {"label": label, "detail": detail, "pct": pct, "children": children}

    cleaned = [clean_node(branch, 0) for branch in branches]
    root_detail = _atlas_cell_text(raw.get("rootDetail"), multiline=True)
    if len(root_detail) > ATLAS_MAX_DETAIL:
        raise ValueError("图谱说明文字过长")
    notes_raw = raw.get("notes") or []
    if not isinstance(notes_raw, list):
        raise ValueError("图谱备注格式不正确")
    notes = [_atlas_cell_text(item)[:1000] for item in notes_raw if _atlas_cell_text(item)]
    cleaned_tree = {"branches": cleaned, "rootDetail": root_detail, "notes": notes[:100]}
    for key, limit in (("generator", 40), ("model", 100), ("generated_at", 40)):
        value = _atlas_cell_text(raw.get(key))
        if value:
            cleaned_tree[key] = value[:limit]
    version = _atlas_cell_text(raw.get("atlas_version"))
    if version.isdigit():
        cleaned_tree["atlas_version"] = int(version)
    source_ids = raw.get("source_ids")
    if isinstance(source_ids, list):
        ids: list[str] = []
        for sid in source_ids:
            sid = str(sid or "").strip()
            if re.fullmatch(r"S\d{1,3}", sid) and sid not in ids:
                ids.append(sid)
        if ids:
            cleaned_tree["source_ids"] = ids[:40]
    return cleaned_tree


def _atlas_export_rows(tree: dict) -> tuple[list[tuple[list[str], str, str]], int]:
    rows: list[tuple[list[str], str, str]] = []

    def walk(node: dict, path: list[str]) -> None:
        current = [*path, node.get("label", "")]
        rows.append((current, node.get("pct", ""), node.get("detail", "")))
        for child in node.get("children") or []:
            walk(child, current)

    for branch in tree.get("branches") or []:
        walk(branch, [])
    max_depth = max((len(path) for path, _, _ in rows), default=1)
    return rows, max_depth


def _atlas_xlsx_bytes(tree: dict) -> bytes:
    rows, max_depth = _atlas_export_rows(tree)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "图谱"
    for level in range(max_depth):
        sheet.cell(row=1, column=2 + level, value=level)
    pct_col = 2 + max_depth
    note_col = pct_col + 1
    sheet.cell(row=1, column=pct_col, value="占比")
    sheet.cell(row=1, column=note_col, value="说明")
    head_fill = PatternFill("solid", fgColor="DCE6F1")
    thin = Side(style="thin", color="D0D7E2")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for col in range(2, note_col + 1):
        cell = sheet.cell(row=1, column=col)
        cell.font = Font(bold=True, color="1F3864")
        cell.fill = head_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
    for row_index, (path, pct, detail) in enumerate(rows, start=2):
        for level, label in enumerate(path):
            sheet.cell(row=row_index, column=2 + level, value=label)
        sheet.cell(row=row_index, column=pct_col, value=pct)
        sheet.cell(row=row_index, column=note_col, value=detail)
        for col in range(2, note_col + 1):
            cell = sheet.cell(row=row_index, column=col)
            cell.alignment = Alignment(vertical="center", wrap_text=(col == note_col))
            cell.border = border
    sheet.column_dimensions["A"].width = 4
    for level in range(max_depth):
        sheet.column_dimensions[get_column_letter(2 + level)].width = 20
    sheet.column_dimensions[get_column_letter(pct_col)].width = 12
    sheet.column_dimensions[get_column_letter(note_col)].width = 60
    sheet.freeze_panes = "B2"

    help_sheet = workbook.create_sheet("填写说明")
    instructions = [
        ("疾病图谱人工修改 · 填写说明", ""),
        ("1", "第1行是层级号（0、1、2…），每列一个层级；最后两列固定为“占比 / 说明”。"),
        ("2", "每一行是一个节点的完整路径：从层级0填到该节点所在层级为止，后面层级列留空；占比、说明填在本行末尾两列。"),
        ("3", "只填叶子行也可以，未单独写父级行的节点会自动生成。"),
        ("4", "行顺序就是同级节点的显示顺序（从上到下）。"),
        ("5", "不要修改第1行层级号和“占比 / 说明”两列表头；上传仅支持 .xlsx。"),
        ("6", "若需增加更深层级：在“占比”列左侧插入一列，第1行填下一个层级号。"),
    ]
    for item in instructions:
        help_sheet.append(list(item))
    help_sheet["A1"].font = Font(bold=True, size=13, color="1F3864")
    help_sheet.column_dimensions["A"].width = 6
    help_sheet.column_dimensions["B"].width = 100
    for row in help_sheet.iter_rows(min_row=2, max_row=help_sheet.max_row, min_col=1, max_col=2):
        for cell in row:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _parse_atlas_workbook(data: bytes) -> dict:
    if not data:
        raise ValueError("请上传 .xlsx 文件")
    if len(data) > ATLAS_MAX_BYTES:
        raise ValueError("文件过大（最多 2MB）")
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("无法读取 Excel，请确认是有效的 .xlsx 文件") from exc
    sheet = workbook["图谱"] if "图谱" in workbook.sheetnames else workbook.active
    rows_iter = sheet.iter_rows(values_only=True)
    try:
        first_row = next(rows_iter)
    except StopIteration as exc:
        raise ValueError("Excel 为空") from exc
    headers = [_atlas_cell_text(value) for value in first_row]
    pct_col = next((i for i, value in enumerate(headers) if value in ("占比", "占比(%)", "占比（%）")), None)
    note_col = next((i for i, value in enumerate(headers) if value in ("说明", "备注")), None)
    if pct_col is None or note_col is None:
        raise ValueError("表头缺少“占比”或“说明”列")
    meta_start = min(pct_col, note_col)
    level_columns: list[tuple[int, int]] = []
    for index in range(1, meta_start):
        header = headers[index]
        if not header:
            continue
        try:
            level = int(float(header))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"层级列表头“{header}”不是数字") from exc
        if level < 0 or level > ATLAS_MAX_DEPTH:
            raise ValueError(f"层级号超出范围：{header}")
        level_columns.append((level, index))
    if not level_columns:
        raise ValueError("缺少层级列表头（第1行应为 0、1、2…）")
    levels = [level for level, _ in level_columns]
    if len(set(levels)) != len(levels) or sorted(levels) != list(range(len(levels))):
        raise ValueError("层级号应从 0 开始连续，例如 0、1、2、3")
    level_columns.sort()

    root_children: list[dict] = []
    nodes_by_path: dict[str, dict] = {}
    used_columns = [index for _, index in level_columns] + [pct_col, note_col]
    parsed_rows = 0
    for row_number, row in enumerate(rows_iter, start=2):
        values = list(row) + [None] * max(0, len(headers) - len(row))
        if all(_atlas_cell_text(values[col]) == "" for col in used_columns if col < len(values)):
            continue
        path: list[str] = []
        for position, (_level, col) in enumerate(level_columns):
            value = values[col] if col < len(values) else None
            text = _atlas_cell_text(value)
            if not text:
                continue
            if position > len(path):
                raise ValueError(f"第 {row_number} 行：层级路径中间有空缺，请从层级0连续填写")
            if len(text) > ATLAS_MAX_LABEL:
                raise ValueError(f"第 {row_number} 行：节点名称过长（最多 {ATLAS_MAX_LABEL} 字）")
            path.append(text)
        if not path:
            raise ValueError(f"第 {row_number} 行：缺少节点名称")
        pct = _atlas_cell_text(values[pct_col] if pct_col < len(values) else None)
        detail = _atlas_cell_text(values[note_col] if note_col < len(values) else None, multiline=True)
        if len(pct) > ATLAS_MAX_PCT:
            raise ValueError(f"第 {row_number} 行：占比文字过长")
        if len(detail) > ATLAS_MAX_DETAIL:
            raise ValueError(f"第 {row_number} 行：说明文字过长")
        parent: dict | None = None
        path_key_parts: list[str] = []
        for label in path:
            path_key_parts.append(label)
            key = "\x1f".join(path_key_parts)
            node = nodes_by_path.get(key)
            if node is None:
                node = {"label": label, "detail": "", "pct": "", "children": []}
                nodes_by_path[key] = node
                if len(nodes_by_path) > ATLAS_MAX_NODES:
                    raise ValueError(f"节点数量过多（最多 {ATLAS_MAX_NODES} 个）")
                if parent is None:
                    root_children.append(node)
                else:
                    parent["children"].append(node)
            parent = node
        if parent is None:
            continue
        if pct:
            parent["pct"] = pct
        if detail:
            parent["detail"] = detail
        parsed_rows += 1
    if not root_children:
        raise ValueError("Excel 中没有可用的图谱节点")
    return {
        "tree": {"branches": root_children, "rootDetail": "", "notes": []},
        "stats": {
            "rows": parsed_rows,
            "nodes": len(nodes_by_path),
            "max_depth": max(len(key.split("\x1f")) for key in nodes_by_path),
        },
    }


def _disease_detail(row: Disease, snapshot: DiseaseDisplaySnapshot | None) -> dict:
    data = to_dict(row)
    payload = None
    if snapshot is not None:
        try:
            parsed = json.loads(snapshot.snapshot_json or "{}")
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            # 业务字段始终取库中最新值；来源、版本、统计多行取保存的展示快照。
            parsed["fields"] = data
            payload = parsed
    detail = {
        **data,
        "display_snapshot": payload,
        "refreshed_at": _format_db_time(snapshot.refreshed_at) if snapshot is not None else "",
    }
    if payload is not None and isinstance(payload.get("refresh_changes"), dict):
        detail["refresh_changes"] = payload["refresh_changes"]
    return detail


def _filtered_query(db: Session, q: str = "", category: str = "", review_status: str = ""):
    query = db.query(Disease)
    keyword = str(q or "").strip()
    if keyword:
        pattern = f"%{keyword}%"
        query = query.filter(or_(
            Disease.disease_name.like(pattern),
            Disease.aliases.like(pattern),
            Disease.abbreviation.like(pattern),
            Disease.disease_code.like(pattern),
            Disease.category.like(pattern),
            Disease.treatment_drugs.like(pattern),
        ))
    if str(category or "").strip():
        query = query.filter(Disease.category == str(category).strip())
    if str(review_status or "").strip():
        query = query.filter(Disease.review_status == str(review_status).strip())
    return query


def _xlsx_bytes(rows: list[Disease] | list[dict], include_rows: bool = True) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "疾病信息"
    sheet.append(HEADERS)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="center", vertical="center")
    if include_rows:
        for row in rows:
            if isinstance(row, dict):
                sheet.append([row.get(header, "") for header in HEADERS])
            else:
                sheet.append(export_row(row))
    sheet.freeze_panes = "A2"
    for index, header in enumerate(HEADERS, start=1):
        width = min(max(len(header) * 2 + 2, 12), 40)
        sheet.column_dimensions[get_column_letter(index)].width = width
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _rows_from_xlsx(data: bytes) -> list[dict]:
    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet = workbook.active
        headers: list[str | None] | None = None
        rows: list[dict] = []
        for raw in sheet.iter_rows(values_only=True):
            if headers is None:
                if not raw or all(value in (None, "") for value in raw):
                    continue
                headers = [canonical_header(value) if value not in (None, "") else None for value in raw]
                continue
            if not raw or all(value in (None, "") for value in raw):
                continue
            row = {}
            for index, value in enumerate(raw):
                if index < len(headers) and headers[index] and value not in (None, ""):
                    row[headers[index]] = value
            if row:
                rows.append(row)
        if headers is None:
            raise ValueError("Excel 缺少表头")
        if not any(headers):
            raise ValueError("Excel 表头中没有可识别字段")
        return rows
    finally:
        workbook.close()


def _rows_from_csv(data: bytes) -> list[dict]:
    text = None
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("CSV 编码无法识别，请使用 UTF-8 或 GB18030")
    headers: list[str | None] | None = None
    rows: list[dict] = []
    for raw in csv.reader(io.StringIO(text)):
        if not raw or all(not str(value).strip() for value in raw):
            continue
        if headers is None:
            headers = [canonical_header(value) for value in raw]
            continue
        row = {}
        for index, value in enumerate(raw):
            if index < len(headers) and headers[index] and str(value).strip():
                row[headers[index]] = value
        if row:
            rows.append(row)
    if headers is None:
        raise ValueError("CSV 缺少表头")
    if not any(headers):
        raise ValueError("CSV 表头中没有可识别字段")
    return rows


async def _read_import_rows(request: Request) -> list[dict]:
    body = await request.body()
    if not body:
        raise HTTPException(status_code=400, detail="导入内容为空")
    stripped = body.lstrip()
    if stripped[:1] in (b"[", b"{"):
        try:
            payload = json.loads(body.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"JSON 解析失败: {exc}") from exc
        rows = payload.get("rows") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise HTTPException(status_code=400, detail="JSON 需为行数组，或 {\"rows\": [...]}")
        return [row for row in rows if isinstance(row, dict)]
    try:
        if body[:2] == b"PK":
            return _rows_from_xlsx(body)
        return _rows_from_csv(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"文件解析失败: {exc}") from exc


@router.get("/diseases")
def list_diseases(
    q: str = "",
    category: str = "",
    review_status: str = "",
    limit: int = 100,
    offset: int = 0,
    db: Session = Depends(get_db),
    _user=Depends(require_user),
):
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    query = _filtered_query(db, q=q, category=category, review_status=review_status)
    total = query.count()
    rows = (
        query.order_by(Disease.updated_time.desc(), Disease.disease_id.asc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    snapshots = _snapshot_meta_by_ids(db, [row.disease_id for row in rows])
    return {
        "items": [_library_item(row, snapshots.get(row.disease_id)) for row in rows],
        "total": total,
    }


@router.get("/diseases/template")
def disease_template(_user=Depends(require_user)):
    data = _xlsx_bytes([], include_rows=False)
    return Response(
        content=data,
        media_type=XLSX_MEDIA,
        headers={"Content-Disposition": 'attachment; filename="disease_template.xlsx"'},
    )


@router.get("/diseases/lookup")
def lookup_disease(
    name: str = "",
    db: Session = Depends(get_db),
    _user=Depends(require_user),
):
    """按病名/别名/缩写/编码做规范化精确匹配，命中就打开库内资料，不做模糊搜索。"""
    matches = _exact_library_matches(db, name)
    snapshots = _snapshot_meta_by_ids(db, [row.disease_id for row in matches])
    return {
        "matched": bool(matches),
        "items": [_library_item(row, snapshots.get(row.disease_id)) for row in matches],
    }


@router.post("/diseases/search")
async def search_disease(payload: dict, _user=Depends(require_user)):
    """在线检索疾病信息（不写库）：内置官方资料 + 网上资料，由模型按当前表头整理。"""
    name = str(payload.get("disease_name") or payload.get("name") or payload.get("q") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="请输入疾病名称")
    try:
        result = await run_in_threadpool(run_disease_search, name, payload.get("links"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except DiseaseSearchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return result


@router.post("/diseases/search/export")
async def export_search_result(payload: dict, _user=Depends(require_user)):
    """把当前检索结果导出为 Excel / CSV（不写库）。"""
    fields = payload.get("fields")
    if not isinstance(fields, dict) or not any(str(fields.get(header) or "").strip() for header in HEADERS):
        raise HTTPException(status_code=400, detail="没有可导出的检索结果")
    row = {}
    for header in HEADERS:
        value = fields.get(header, "")
        if value is None:
            value = ""
        elif isinstance(value, (list, tuple)):
            value = "；".join(str(item) for item in value)
        elif isinstance(value, dict):
            value = ""
        row[header] = str(value)[:32000]
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if str(payload.get("format") or "xlsx").lower() == "csv":
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(HEADERS)
        writer.writerow([row[header] for header in HEADERS])
        data = buffer.getvalue().encode("utf-8-sig")
        return Response(
            content=data,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="disease_search_{stamp}.csv"'},
        )
    data = _xlsx_bytes([row])
    return Response(
        content=data,
        media_type=XLSX_MEDIA,
        headers={"Content-Disposition": f'attachment; filename="disease_search_{stamp}.xlsx"'},
    )


@router.post("/diseases/atlas/export")
async def export_disease_atlas(payload: dict, _user=Depends(require_user)):
    """把当前疾病图谱（原始或人工版本）导出为可编辑的层级路径表 .xlsx。"""
    raw_tree = payload.get("tree") if isinstance(payload.get("tree"), dict) else payload
    try:
        tree = _clean_atlas_tree(raw_tree)
        data = await run_in_threadpool(_atlas_xlsx_bytes, tree)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=data,
        media_type=XLSX_MEDIA,
        headers={"Content-Disposition": 'attachment; filename="disease_atlas.xlsx"'},
    )


@router.get("/diseases/atlas/meta")
def atlas_generation_meta(_user=Depends(require_user)):
    """返回当前图谱生成使用的模型名，供前端加载提示展示。"""
    return {"model": THINK_MODEL}


@router.post("/diseases/atlas/generate")
async def generate_atlas(payload: dict, _user=Depends(require_user)):
    """点击图谱时重读已留存的来源链接，由 think 模型按原始资料生成图谱（不写库）。"""
    try:
        result = await run_in_threadpool(
            generate_disease_atlas,
            payload.get("disease_name"),
            payload.get("mode"),
            payload.get("variant_title"),
            payload.get("primary_sources") or [],
            payload.get("proportion_sources") or [],
            payload.get("draft_text"),
            payload.get("sources") or [],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except DiseaseAtlasError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return result


@router.post("/diseases/atlas/import")
async def import_disease_atlas(request: Request, _user=Depends(require_user)):
    """解析人工修改后的图谱 Excel（原始请求体为 .xlsx 字节）。"""
    data = await request.body()
    try:
        parsed = await run_in_threadpool(_parse_atlas_workbook, data)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "tree": parsed["tree"], "stats": parsed["stats"]}


@router.post("/diseases/{disease_id}/atlas")
def save_disease_atlas(
    disease_id: str,
    payload: dict,
    request: Request,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin),
):
    """保存某个分型变体的原始/人工图谱；同一变体的原始版与人工版分开保存。"""
    row = db.query(Disease).filter(Disease.disease_id == disease_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="疾病不存在")
    variant_key = str(payload.get("variant_key") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,120}", variant_key):
        raise HTTPException(status_code=400, detail="图谱变体标识不正确")
    snapshot = db.get(DiseaseDisplaySnapshot, disease_id)
    data: dict = {}
    if snapshot is not None:
        try:
            parsed_snapshot = json.loads(snapshot.snapshot_json or "{}")
        except (TypeError, ValueError):
            parsed_snapshot = {}
        if isinstance(parsed_snapshot, dict):
            data = parsed_snapshot
    records = data.get("atlas_records")
    if not isinstance(records, dict):
        records = {}
    existing = records.get(variant_key)
    record = dict(existing) if isinstance(existing, dict) else {}
    title = str(payload.get("title") or "").strip()[:200]
    if title:
        record["title"] = title
    if "sources" in payload:
        sources_raw = payload.get("sources") or []
        if not isinstance(sources_raw, list):
            raise HTTPException(status_code=400, detail="图谱来源格式不正确")
        record["sources"] = [str(item).strip()[:60] for item in sources_raw if str(item).strip()][:60]
    try:
        if "auto" in payload and payload.get("auto") is not None:
            record["auto"] = _clean_atlas_tree(payload.get("auto"))
        if "manual" in payload:
            if payload.get("manual") is None:
                record.pop("manual", None)
            else:
                manual_tree = _clean_atlas_tree(payload.get("manual"))
                manual_tree["updated_at"] = datetime.now().isoformat(timespec="seconds")
                manual_tree["updated_by"] = current_user.username
                manual_tree["filename"] = str(payload.get("filename") or "").strip()[:200]
                record["manual"] = manual_tree
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    now = datetime.now()
    if record:
        record["updated_at"] = now.isoformat(timespec="seconds")
        records[variant_key] = record
    else:
        records.pop(variant_key, None)
    data["atlas_records"] = records
    try:
        snapshot_text = json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="图谱记录不是可保存的 JSON") from exc
    if len(snapshot_text) > 8 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="图谱记录过大，无法保存")
    if snapshot is None:
        snapshot = DiseaseDisplaySnapshot(
            disease_id=disease_id,
            snapshot_json=snapshot_text,
            created_at=now,
            updated_at=now,
        )
    else:
        snapshot.snapshot_json = snapshot_text
        snapshot.updated_at = now
    db.add(snapshot)
    db.commit()
    action = "保存人工图谱" if record.get("manual") else "保存原始图谱"
    write_audit(
        "disease_atlas_update",
        actor=actor_snapshot(current_user),
        request=request,
        resource_type="disease",
        resource_id=disease_id,
        row_count=1,
        extra={"variant_key": variant_key, "has_manual": bool(record.get("manual"))},
        message=f"{action}：{row.disease_name}",
    )
    return {
        "ok": True,
        "variant_key": variant_key,
        "has_manual": bool(record.get("manual")),
        "atlas_records": records,
    }


@router.get("/diseases/export")
def export_diseases(
    file_format: str = Query("xlsx", alias="format"),
    q: str = "",
    category: str = "",
    review_status: str = "",
    db: Session = Depends(get_db),
    _user=Depends(require_user),
):
    query = _filtered_query(db, q=q, category=category, review_status=review_status)
    rows = query.order_by(Disease.updated_time.desc(), Disease.disease_id.asc()).all()
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if str(file_format or "").lower() == "csv":
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(HEADERS)
        for row in rows:
            writer.writerow(export_row(row))
        data = buffer.getvalue().encode("utf-8-sig")
        return Response(
            content=data,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="diseases_export_{stamp}.csv"'},
        )
    data = _xlsx_bytes(rows)
    return Response(
        content=data,
        media_type=XLSX_MEDIA,
        headers={"Content-Disposition": f'attachment; filename="diseases_export_{stamp}.xlsx"'},
    )


@router.post("/diseases/export-selected")
def export_selected_diseases(
    payload: dict,
    db: Session = Depends(get_db),
    _user=Depends(require_user),
):
    """按疾病ID导出勾选行，返回与常规导出相同结构的 Excel / CSV。"""
    raw_ids = (payload or {}).get("ids") or []
    ids = list(dict.fromkeys(str(item).strip() for item in raw_ids if str(item).strip()))[:500]
    if not ids:
        raise HTTPException(status_code=400, detail="请先勾选要导出的疾病")
    rows_by_id = {
        row.disease_id: row
        for row in db.query(Disease).filter(Disease.disease_id.in_(ids)).all()
    }
    rows = [rows_by_id[item_id] for item_id in ids if item_id in rows_by_id]
    if not rows:
        raise HTTPException(status_code=404, detail="选中的疾病不存在")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if str((payload or {}).get("format") or "xlsx").lower() == "csv":
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(HEADERS)
        for row in rows:
            writer.writerow(export_row(row))
        data = buffer.getvalue().encode("utf-8-sig")
        return Response(
            content=data,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="diseases_selected_{stamp}.csv"'},
        )
    data = _xlsx_bytes(rows)
    return Response(
        content=data,
        media_type=XLSX_MEDIA,
        headers={"Content-Disposition": f'attachment; filename="diseases_selected_{stamp}.xlsx"'},
    )


@router.post("/diseases/import")
async def import_diseases(
    request: Request,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin),
):
    rows = await _read_import_rows(request)
    if not rows:
        raise HTTPException(status_code=400, detail="没有可导入的数据行")
    if len(rows) > MAX_IMPORT_ROWS:
        raise HTTPException(status_code=400, detail=f"单次最多导入 {MAX_IMPORT_ROWS} 行")
    created = 0
    updated = 0
    errors = []
    for index, raw in enumerate(rows, start=1):
        try:
            values = clean_payload(raw)
            if not values:
                raise ValueError("没有可识别字段")
            action = None
            disease_id = values.get("disease_id")
            target = None
            if disease_id:
                target = db.query(Disease).filter(Disease.disease_id == disease_id).first()
            if target is None and values.get("disease_code"):
                target = db.query(Disease).filter(Disease.disease_code == values["disease_code"]).first()
            now = datetime.now()
            if target is None:
                if not values.get("disease_name"):
                    raise ValueError("缺少疾病名称")
                values = dict(values)
                if not values.get("disease_id"):
                    values["disease_id"] = next_disease_id(db)
                values.setdefault("review_status", "待审核")
                if not values.get("review_status"):
                    values["review_status"] = "待审核"
                row = Disease(**values)
                row.updated_time = now
                row.created_at = now
                row.created_by = current_user.username
                row.updated_by = current_user.username
                db.add(row)
                action = "created"
            else:
                if "disease_name" in values and not values["disease_name"]:
                    raise ValueError("疾病名称不能为空")
                values.pop("disease_id", None)
                for key, value in values.items():
                    setattr(target, key, value)
                target.updated_time = now
                target.updated_by = current_user.username
                action = "updated"
                _clear_refresh_changes(db, target.disease_id)
            db.commit()
            if action == "created":
                created += 1
            else:
                updated += 1
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            errors.append({"row": index, "error": str(exc)})
            logger.warning("疾病导入第 %s 行失败: %s", index, exc)
    write_audit(
        "disease_import",
        actor=actor_snapshot(current_user),
        request=request,
        resource_type="disease",
        row_count=created + updated,
        extra={"created": created, "updated": updated, "errors": len(errors)},
        message=f"导入疾病信息：新增 {created}，更新 {updated}，失败 {len(errors)}",
    )
    return {"created": created, "updated": updated, "errors": errors, "total": len(rows)}


@router.post("/diseases")
def create_disease(
    payload: dict,
    request: Request,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin),
):
    wrapper = isinstance(payload.get("fields"), dict)
    raw_snapshot = payload.get("display_snapshot")
    fields_payload = payload["fields"] if wrapper else {
        key: value for key, value in (payload or {}).items() if key != "display_snapshot"
    }
    try:
        values = clean_payload(fields_payload)
        if raw_snapshot is not None:
            _clean_display_snapshot(raw_snapshot, {})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not values.get("disease_name"):
        raise HTTPException(status_code=400, detail="缺少疾病名称")
    if values.get("disease_id"):
        if db.query(Disease).filter(Disease.disease_id == values["disease_id"]).first():
            raise HTTPException(status_code=409, detail="疾病ID已存在")
    else:
        values["disease_id"] = next_disease_id(db)
    if not values.get("review_status"):
        values["review_status"] = "待审核"
    now = datetime.now()
    row = Disease(**values)
    row.updated_time = now
    row.created_at = now
    row.created_by = current_user.username
    row.updated_by = current_user.username
    db.add(row)
    try:
        db.flush()
        if raw_snapshot is not None:
            _store_display_snapshot(db, row.disease_id, raw_snapshot, to_dict(row))
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="疾病编码已存在") from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.refresh(row)
    after = to_dict(row)
    write_audit(
        "disease_create",
        actor=actor_snapshot(current_user),
        request=request,
        resource_type="disease",
        resource_id=row.disease_id,
        row_count=1,
        after=after,
        message=f"新增疾病 {row.disease_name}",
    )
    return after


@router.get("/diseases/{disease_id}")
def get_disease(
    disease_id: str,
    db: Session = Depends(get_db),
    _user=Depends(require_user),
):
    row = db.query(Disease).filter(Disease.disease_id == disease_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="疾病不存在")
    return _disease_detail(row, db.get(DiseaseDisplaySnapshot, disease_id))


@router.patch("/diseases/{disease_id}")
def update_disease(
    disease_id: str,
    payload: dict,
    request: Request,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin),
):
    row = db.query(Disease).filter(Disease.disease_id == disease_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="疾病不存在")
    try:
        values = clean_payload(payload, allow_id=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not values:
        raise HTTPException(status_code=400, detail="没有可更新字段")
    if "disease_name" in values and not values["disease_name"]:
        raise HTTPException(status_code=400, detail="疾病名称不能为空")
    before = to_dict(row)
    for key, value in values.items():
        setattr(row, key, value)
    if set(values) - {"review_status", "note"}:
        _clear_refresh_changes(db, disease_id)
    row.updated_time = datetime.now()
    row.updated_by = current_user.username
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="疾病编码已存在") from exc
    db.refresh(row)
    after = to_dict(row)
    write_audit(
        "disease_update",
        actor=actor_snapshot(current_user),
        request=request,
        resource_type="disease",
        resource_id=row.disease_id,
        row_count=1,
        before=before,
        after=after,
        message=f"修改疾病 {row.disease_name}",
    )
    return after


@router.post("/diseases/{disease_id}/refresh")
async def refresh_disease(
    disease_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin),
):
    """重新在线检索并覆盖该疾病，保留审核状态和备注，同时刷新展示快照。"""
    row = db.query(Disease).filter(Disease.disease_id == disease_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="疾病不存在")
    query_name = str(row.disease_name or "").strip()
    if not query_name:
        raise HTTPException(status_code=400, detail="该疾病缺少名称，无法更新")
    try:
        result = await run_in_threadpool(run_disease_search, query_name, None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except DiseaseSearchError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    before = to_dict(row)
    old_snapshot = db.get(DiseaseDisplaySnapshot, disease_id)
    old_payload: dict = {}
    if old_snapshot is not None:
        try:
            parsed_old = json.loads(old_snapshot.snapshot_json or "{}")
        except (TypeError, ValueError):
            parsed_old = None
        if isinstance(parsed_old, dict):
            old_payload = parsed_old
    preserved = {"review_status": row.review_status, "note": row.note}
    now = datetime.now()
    try:
        values = clean_payload(result.get("fields") or {}, allow_id=False)
        for key, value in values.items():
            if key in preserved:
                continue
            setattr(row, key, value)
        for key, value in preserved.items():
            setattr(row, key, value)
        row.updated_time = now
        row.updated_by = current_user.username
        final_fields = to_dict(row)
        refresh_changes = _build_refresh_changes(
            before, final_fields, now,
            result=result,
            old_payload=old_payload,
            previous_checked_at=old_snapshot.refreshed_at if old_snapshot is not None else None,
        )
        snapshot_payload = {**result, "refresh_changes": refresh_changes}
        if isinstance(old_payload.get("atlas_records"), dict):
            snapshot_payload["atlas_records"] = old_payload["atlas_records"]
        _store_display_snapshot(db, disease_id, snapshot_payload, final_fields, refreshed_at=now)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="疾病编码已存在") from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.refresh(row)
    after = to_dict(row)
    write_audit(
        "disease_refresh",
        actor=actor_snapshot(current_user),
        request=request,
        resource_type="disease",
        resource_id=row.disease_id,
        row_count=1,
        before=before,
        after=after,
        message=f"更新疾病 {row.disease_name}",
    )
    return _disease_detail(row, db.get(DiseaseDisplaySnapshot, disease_id))


@router.delete("/diseases/{disease_id}")
def delete_disease(
    disease_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user=Depends(require_admin),
):
    row = db.query(Disease).filter(Disease.disease_id == disease_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="疾病不存在")
    before = to_dict(row)
    disease_name = row.disease_name
    snapshot = db.get(DiseaseDisplaySnapshot, disease_id)
    if snapshot is not None:
        db.delete(snapshot)
    db.delete(row)
    db.commit()
    write_audit(
        "disease_delete",
        actor=actor_snapshot(current_user),
        request=request,
        resource_type="disease",
        resource_id=disease_id,
        row_count=1,
        before=before,
        message=f"删除疾病 {disease_name}",
    )
    return {"deleted": disease_id}
