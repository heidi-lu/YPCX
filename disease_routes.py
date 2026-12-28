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
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from auth import actor_snapshot, require_admin, require_user, write_audit
from db import get_db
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
    "refresh_changes",
}
REFRESH_CHANGE_EXCLUDED = {"疾病ID", "审核状态", "备注", "更新时间"}
REFRESH_CORE_FIELDS = ("治疗方案", "治疗药品名称")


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


def _categorize_refresh_changes(changed_fields: list, changes: dict) -> dict:
    core_fields: list[str] = []
    supplemented_fields: list[str] = []
    added_fields: list[str] = []
    removed_fields: list[str] = []
    for header in changed_fields:
        change_type = (changes.get(header) or {}).get("type") or "changed"
        if change_type == "added":
            added_fields.append(header)
        elif change_type == "removed":
            removed_fields.append(header)
        elif header in REFRESH_CORE_FIELDS:
            core_fields.append(header)
        else:
            supplemented_fields.append(header)
    return {
        "core_fields": core_fields,
        "supplemented_fields": supplemented_fields,
        "added_fields": added_fields,
        "removed_fields": removed_fields,
    }


def _build_refresh_changes(
    before: dict,
    after: dict,
    refreshed_at: datetime | None = None,
    *,
    epidemiology_before: object = None,
    epidemiology_after: object = None,
) -> dict:
    """对比刷新前后的业务字段，区分核心更新与补充完善/首次补全/清空。

    治疗方案、治疗药品名称属于核心更新；旧的流行病学多行明细发生变化时
    单独用 statistics_changed 标记。完整差异始终保留在 changes 里。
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
    categories = _categorize_refresh_changes(changed_fields, changes)
    old_stats = _normalize_epidemiology_rows(epidemiology_before)
    new_stats = _normalize_epidemiology_rows(epidemiology_after)
    statistics_changed = bool(old_stats) and old_stats != new_stats
    return {
        "refreshed_at": _format_db_time(refreshed_at),
        "changed_fields": changed_fields,
        "count": len(changed_fields),
        "changes": changes,
        **categories,
        "statistics_changed": statistics_changed,
        "core_count": len(categories["core_fields"]) + (1 if statistics_changed else 0),
    }


def _normalize_refresh_changes(raw: object) -> dict | None:
    """兼容旧版 refresh_changes（无 core_fields 等分类字段），读时补齐分类。"""
    if not isinstance(raw, dict):
        return None
    category_keys = ("core_fields", "supplemented_fields", "added_fields", "removed_fields",
                     "statistics_changed", "core_count")
    if all(key in raw for key in category_keys):
        return raw
    changes = raw.get("changes") if isinstance(raw.get("changes"), dict) else {}
    raw_fields = raw.get("changed_fields")
    changed_fields = [str(header) for header in raw_fields] if isinstance(raw_fields, list) else list(changes)
    categories = _categorize_refresh_changes(changed_fields, changes)
    statistics_changed = bool(raw.get("statistics_changed", False))
    return {
        **raw,
        **categories,
        "statistics_changed": statistics_changed,
        "core_count": len(categories["core_fields"]) + (1 if statistics_changed else 0),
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
    if payload is not None:
        normalized_changes = _normalize_refresh_changes(payload.get("refresh_changes"))
        if normalized_changes is not None:
            payload = {**payload, "refresh_changes": normalized_changes}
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
    """在线检索疾病信息（不写库）：内置官方资料 + 网上资料，由模型按 48 个字段整理。"""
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
    old_epidemiology: list = []
    if old_snapshot is not None:
        try:
            old_payload = json.loads(old_snapshot.snapshot_json or "{}")
        except (TypeError, ValueError):
            old_payload = None
        if isinstance(old_payload, dict) and isinstance(old_payload.get("epidemiology"), list):
            old_epidemiology = old_payload["epidemiology"]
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
            epidemiology_before=old_epidemiology,
            epidemiology_after=result.get("epidemiology") or [],
        )
        snapshot_payload = {**result, "refresh_changes": refresh_changes}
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
