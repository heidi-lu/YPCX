"""登录、账号管理和管理员日志/统计接口。"""
from __future__ import annotations

import logging
import os
from datetime import date as dt_date
from datetime import datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session

import auth
from auth import (
    COOKIE_NAME,
    SESSION_DAYS,
    audit_to_dict,
    create_user,
    require_admin,
    require_user_basic,
    revoke_user_sessions,
    set_user_password,
    user_to_dict,
)
from db import get_db
from models import AuditLog, LlmUsage, SearchUsage, User, UserSession

logger = logging.getLogger(__name__)
router = APIRouter()

MODIFY_ACTIONS = ("draft_update", "drug_update")
APPROVE_ACTIONS = ("approve", "approve_all")


class LoginIn(BaseModel):
    username: str
    password: str


class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str


class CreateUserIn(BaseModel):
    username: str
    password: str
    role: str = "user"


class UpdateUserIn(BaseModel):
    role: str | None = None
    is_active: bool | None = None


class ResetPasswordIn(BaseModel):
    new_password: str


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )


@router.post("/auth/login")
def login(payload: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    username = str(payload.username or "").strip()
    if not username or not payload.password:
        raise HTTPException(status_code=400, detail="请输入用户名和密码")
    if auth.login_is_blocked(request, username):
        auth.write_audit(
            "login_blocked", username=username, request=request, status="error",
            message="登录失败次数过多，暂时锁定",
        )
        raise HTTPException(status_code=429, detail="登录失败次数过多，请稍后再试")

    user = db.query(User).filter(User.username == username).first()
    if not user or not user.is_active or not auth.verify_password(payload.password, user.password_hash):
        auth.record_login_failure(request, username)
        auth.write_audit(
            "login_failed", username=username, request=request, status="error",
            message="用户名或密码错误",
        )
        raise HTTPException(status_code=401, detail="用户名或密码错误")

    auth.clear_login_failures(request, username)
    token, session = auth.create_session(db, user, request)
    user.last_login_at = datetime.now()
    db.commit()
    _set_session_cookie(response, request, token)
    auth.write_audit("login", actor=auth.actor_snapshot(user), request=request)
    return {
        "authenticated": True,
        "user": user_to_dict(user),
        "csrf_token": session.csrf_token,
    }


@router.get("/auth/me")
def me(request: Request, db: Session = Depends(get_db)):
    user, session = auth.resolve_session(request, db)
    if not user or not session:
        return {"authenticated": False}
    return {
        "authenticated": True,
        "user": user_to_dict(user),
        "csrf_token": session.csrf_token,
    }


@router.post("/auth/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    user = require_user_basic(request, db)
    session = getattr(request.state, "session", None)
    if session is not None:
        auth.revoke_session(db, session)
    response.delete_cookie(COOKIE_NAME, path="/")
    auth.write_audit("logout", actor=auth.actor_snapshot(user), request=request)
    return {"ok": True}


@router.post("/auth/change-password")
def change_password(payload: ChangePasswordIn, request: Request, db: Session = Depends(get_db)):
    user = require_user_basic(request, db)
    if not auth.verify_password(payload.old_password, user.password_hash):
        auth.write_audit(
            "password_change_failed", actor=auth.actor_snapshot(user), request=request,
            status="error", message="旧密码错误",
        )
        raise HTTPException(status_code=400, detail="旧密码错误")
    set_user_password(db, user, payload.new_password, must_change=False)
    auth.write_audit("password_change", actor=auth.actor_snapshot(user), request=request)
    return {"ok": True, "user": user_to_dict(user)}


# --------------------------------------------------------------------------
# 管理员：账号
# --------------------------------------------------------------------------
@router.get("/admin/users")
def admin_users(request: Request, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    users = db.query(User).order_by(User.id.asc()).all()
    return [user_to_dict(u) for u in users]


@router.post("/admin/users")
def admin_create_user(payload: CreateUserIn, request: Request, db: Session = Depends(get_db),
                      admin: User = Depends(require_admin)):
    user = create_user(
        db, payload.username, payload.password, payload.role,
        must_change_password=True,
    )
    auth.write_audit(
        "admin_user_create", actor=auth.actor_snapshot(admin), request=request,
        resource_type="user", resource_id=str(user.id),
        after=user_to_dict(user), message=f"创建账号 {user.username}（{user.role}）",
    )
    return user_to_dict(user)


@router.patch("/admin/users/{user_id}")
def admin_update_user(user_id: int, payload: UpdateUserIn, request: Request,
                      db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    before = user_to_dict(user)
    if payload.role is not None:
        role = auth.validate_role(payload.role)
        if user.role == "admin" and role != "admin":
            remaining = db.query(User).filter(User.role == "admin", User.is_active.is_(True), User.id != user.id).count()
            if remaining == 0:
                raise HTTPException(status_code=400, detail="不能取消最后一个管理员")
        user.role = role
    if payload.is_active is not None:
        if user.id == admin.id and not payload.is_active:
            raise HTTPException(status_code=400, detail="不能停用自己")
        if not payload.is_active and user.role == "admin":
            remaining = db.query(User).filter(User.role == "admin", User.is_active.is_(True), User.id != user.id).count()
            if remaining == 0:
                raise HTTPException(status_code=400, detail="不能停用最后一个管理员")
        user.is_active = bool(payload.is_active)
    db.commit()
    db.refresh(user)
    if not user.is_active:
        revoke_user_sessions(db, user.id)
    auth.write_audit(
        "admin_user_update", actor=auth.actor_snapshot(admin), request=request,
        resource_type="user", resource_id=str(user.id),
        before=before, after=user_to_dict(user), message=f"更新账号 {user.username}",
    )
    return user_to_dict(user)


@router.post("/admin/users/{user_id}/reset-password")
def admin_reset_password(user_id: int, payload: ResetPasswordIn, request: Request,
                         db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    set_user_password(db, user, payload.new_password, must_change=True)
    revoke_user_sessions(db, user.id)
    auth.write_audit(
        "admin_user_reset_password", actor=auth.actor_snapshot(admin), request=request,
        resource_type="user", resource_id=str(user.id), message=f"重置账号 {user.username} 密码",
    )
    return {"ok": True}


@router.post("/admin/users/{user_id}/logout")
def admin_force_logout(user_id: int, request: Request, db: Session = Depends(get_db),
                       admin: User = Depends(require_admin)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="用户不存在")
    revoke_user_sessions(db, user.id)
    auth.write_audit(
        "admin_force_logout", actor=auth.actor_snapshot(admin), request=request,
        resource_type="user", resource_id=str(user.id), message=f"强制下线 {user.username}",
    )
    return {"ok": True}


# --------------------------------------------------------------------------
# 管理员：日志与统计
# --------------------------------------------------------------------------
def _bounds(day: dt_date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min)
    return start, start + timedelta(days=1)


_DISEASE_WEB_QUERY_SUFFIXES = (
    " 诊疗指南 临床表现 诊断 治疗 用药",
    " 中国 发病率 患病率 流行病学 统计",
    " 疾病 分型 分期 各型占比 比例 症状 就诊科室 并发症",
    " 英文缩写 英文名 高发人群 高发季节 预防 随访",
    " 主要接诊科室 治疗周期 就诊频率 复诊 随访",
)


def _usage_scene(row, kind: str) -> str:
    """用量行归属：优先新写入的 scene，旧数据按原有字段兼容判断。"""
    scene = str(getattr(row, "scene", "") or "").strip().lower()
    if scene in {"drug", "disease"}:
        return scene
    if kind == "llm":
        return "disease" if str(getattr(row, "stage", "") or "") == "disease_search" else "drug"
    if str(getattr(row, "drug", "") or "").strip():
        return "drug"
    query = str(getattr(row, "query", "") or "").strip()
    if query.endswith(_DISEASE_WEB_QUERY_SUFFIXES):
        return "disease"
    # 目前网页搜索只服务药品和疾病两条业务线，其余旧的无标记记录归药品。
    return "drug"


def _summarize(db: Session, start: datetime, end: datetime) -> dict:
    rows = db.query(AuditLog).filter(AuditLog.created_at >= start, AuditLog.created_at < end).all()
    llm_rows = db.query(LlmUsage).filter(LlmUsage.created_at >= start, LlmUsage.created_at < end).all()
    search_rows = db.query(SearchUsage).filter(SearchUsage.created_at >= start, SearchUsage.created_at < end).all()

    def is_ok(row):
        return (row.status or "ok") == "ok"

    total_cost = sum(float(r.cost_cny or 0) for r in llm_rows) + sum(
        float(r.cost_cny or 0) for r in search_rows
    )
    llm_disease_cost = sum(float(r.cost_cny or 0) for r in llm_rows if _usage_scene(r, "llm") == "disease")
    llm_drug_cost = sum(float(r.cost_cny or 0) for r in llm_rows) - llm_disease_cost
    search_disease_cost = sum(float(r.cost_cny or 0) for r in search_rows if _usage_scene(r, "search") == "disease")
    search_drug_cost = sum(float(r.cost_cny or 0) for r in search_rows) - search_disease_cost
    drug_queries = sum(1 for r in rows if r.action == "query")
    disease_queries = sum(
        1 for r in llm_rows if str(r.stage or "") == "disease_search" and is_ok(r)
    )
    drug_cost = llm_drug_cost + search_drug_cost
    disease_cost = llm_disease_cost + search_disease_cost

    return {
        "active_users": len({r.user_id for r in rows if r.user_id}),
        "queries": sum(1 for r in rows if r.action == "query"),
        "drug_queries": drug_queries,
        "disease_queries": disease_queries,
        "results": sum(int(r.row_count or 0) for r in rows if r.action == "query" and is_ok(r)),
        "modifications": sum(1 for r in rows if r.action in MODIFY_ACTIONS and is_ok(r)),
        "approvals": sum(int(r.row_count or 1) for r in rows if r.action in APPROVE_ACTIONS and is_ok(r)),
        "deletions": sum(int(r.row_count or 1) for r in rows if r.action == "delete" and is_ok(r)),
        "errors": sum(1 for r in rows if not is_ok(r)),
        "login_failed": sum(1 for r in rows if r.action == "login_failed"),
        "unauthorized": sum(1 for r in rows if r.action in ("unauthorized", "forbidden", "csrf_failed", "login_blocked")),
        "api_calls": len(llm_rows) + len(search_rows),
        "llm_calls": len(llm_rows),
        "search_calls": len(search_rows),
        "cost_cny": round(total_cost, 4),
        "drug_cost_cny": round(drug_cost, 4),
        "disease_cost_cny": round(disease_cost, 4),
        "avg_drug_cost_cny": round(drug_cost / drug_queries, 4) if drug_queries else None,
        "avg_disease_cost_cny": round(disease_cost / disease_queries, 4) if disease_queries else None,
    }


@router.get("/admin/stats")
def admin_stats(days: int = 7, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    days = max(1, min(int(days or 7), 30))
    today = dt_date.today()
    start, end = _bounds(today)
    today_summary = _summarize(db, start, end)

    rows = db.query(AuditLog).filter(AuditLog.created_at >= start, AuditLog.created_at < end).all()
    per_user_map: dict[str, dict] = {}
    for r in rows:
        key = r.username or "（未登录）"
        item = per_user_map.setdefault(key, {
            "username": key, "role": r.role or "", "queries": 0, "results": 0,
            "modifications": 0, "approvals": 0, "errors": 0, "last_active": "",
        })
        if r.created_at:
            item["last_active"] = max(item["last_active"], r.created_at.strftime("%Y-%m-%d %H:%M:%S"))
        if r.action == "query":
            item["queries"] += 1
            if (r.status or "ok") == "ok":
                item["results"] += int(r.row_count or 0)
        if r.action in MODIFY_ACTIONS and (r.status or "ok") == "ok":
            item["modifications"] += 1
        if r.action in APPROVE_ACTIONS and (r.status or "ok") == "ok":
            item["approvals"] += int(r.row_count or 1)
        if (r.status or "ok") != "ok":
            item["errors"] += 1

    daily = []
    for offset in range(days - 1, -1, -1):
        day = today - timedelta(days=offset)
        s, e = _bounds(day)
        summary = _summarize(db, s, e)
        summary["date"] = day.isoformat()
        daily.append(summary)

    week_start = start - timedelta(days=6)
    alert_rows = db.query(AuditLog).filter(
        AuditLog.created_at >= week_start,
        AuditLog.action.in_(("api_alert", "login_blocked")),
    ).order_by(AuditLog.id.desc()).limit(20).all()
    alerts = [
        {
            "id": r.id,
            "time": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else "",
            "level": "error" if r.action == "api_alert" else "warning",
            "action": r.action,
            "message": r.message or "",
        }
        for r in alert_rows
    ]

    db_path = ""
    try:
        from config import DATABASE_URL
        db_path = DATABASE_URL.split("sqlite:///")[-1] if "sqlite:///" in DATABASE_URL else DATABASE_URL
    except Exception:  # noqa: BLE001
        pass
    db_size = 0
    if db_path and os.path.exists(db_path):
        db_size = os.path.getsize(db_path)
    manual_count = 0
    try:
        import cde_source
        if os.path.isdir(cde_source.MANUAL_DIR):
            manual_count = len([n for n in os.listdir(cde_source.MANUAL_DIR) if n.lower().endswith((".pdf", ".doc"))])
    except Exception:  # noqa: BLE001
        pass

    return {
        "date": today.isoformat(),
        "days": days,
        "today": today_summary,
        "daily": daily,
        "per_user": sorted(per_user_map.values(), key=lambda x: (-x["queries"], x["username"])),
        "alerts": alerts,
        "system": {
            "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "db_size_mb": round(db_size / 1024 / 1024, 2),
            "manual_count": manual_count,
            "user_count": db.query(User).count(),
            "active_sessions": db.query(UserSession).filter(
                UserSession.revoked_at.is_(None),
                UserSession.expires_at >= datetime.now(),
            ).count(),
        },
    }


@router.get("/admin/audit")
def admin_audit(date: str = "", username: str = "", action: str = "", limit: int = 200,
                db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    limit = max(1, min(int(limit or 200), 500))
    query = db.query(AuditLog)
    if date:
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="日期格式应为 YYYY-MM-DD")
        start, end = _bounds(day)
        query = query.filter(AuditLog.created_at >= start, AuditLog.created_at < end)
    if username:
        query = query.filter(AuditLog.username.contains(username.strip()))
    if action:
        query = query.filter(AuditLog.action == action.strip())
    rows = query.order_by(AuditLog.id.desc()).limit(limit).all()
    return {"items": [audit_to_dict(r) for r in rows], "limit": limit}
