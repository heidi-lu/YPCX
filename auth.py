"""账号、会话、权限和审计日志的基础服务。

这里只放服务层逻辑；路由在 auth_routes.py，现有业务路由在 main.py 里通过
require_user / require_admin 接入。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from db import SessionLocal, get_db
from models import AuditLog, User, UserSession

logger = logging.getLogger(__name__)

COOKIE_NAME = "ypcx_session"
SESSION_DAYS = int(os.getenv("YPCX_SESSION_DAYS", "7"))
LOGIN_MAX_FAILURES = int(os.getenv("YPCX_LOGIN_MAX_FAILURES", "5"))
LOGIN_WINDOW_SECONDS = int(os.getenv("YPCX_LOGIN_WINDOW_SECONDS", "300"))
ROLES = ("admin", "user")
USERNAME_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9_.·-]{2,32}$")

_failed_logins: dict[tuple[str, str], list[float]] = {}
_failed_lock = threading.Lock()


# --------------------------------------------------------------------------
# 密码 / 会话
# --------------------------------------------------------------------------
def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_password(password: str) -> str:
    """scrypt 哈希，格式：scrypt$n$r$p$salt$hash。"""
    raw = str(password or "").encode("utf-8")
    salt = secrets.token_bytes(16)
    n, r, p = 2 ** 14, 8, 1
    dk = hashlib.scrypt(raw, salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${_b64e(salt)}${_b64e(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, n, r, p, salt_b64, hash_b64 = str(stored or "").split("$", 5)
        if algorithm != "scrypt":
            return False
        salt = _b64d(salt_b64)
        expected = _b64d(hash_b64)
        actual = hashlib.scrypt(
            str(password or "").encode("utf-8"),
            salt=salt, n=int(n), r=int(r), p=int(p), dklen=len(expected),
        )
        return hmac.compare_digest(actual, expected)
    except Exception:  # noqa: BLE001
        return False


def validate_password(password: str) -> None:
    if len(str(password or "")) < 8:
        raise HTTPException(status_code=400, detail="密码至少 8 位")


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def create_session(db: Session, user: User, request: Request | None = None) -> tuple[str, UserSession]:
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    now = datetime.now()
    session = UserSession(
        user_id=user.id,
        token_hash=_token_hash(token),
        csrf_token=csrf,
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(days=SESSION_DAYS),
        ip=client_ip(request),
        user_agent=(request.headers.get("user-agent", "")[:500] if request else ""),
    )
    db.add(session)
    db.commit()
    db.refresh(session)
    return token, session


def revoke_session(db: Session, session: UserSession) -> None:
    session.revoked_at = datetime.now()
    db.commit()


def revoke_user_sessions(db: Session, user_id: int) -> None:
    now = datetime.now()
    db.query(UserSession).filter(
        UserSession.user_id == user_id,
        UserSession.revoked_at.is_(None),
    ).update({UserSession.revoked_at: now}, synchronize_session=False)
    db.commit()


def resolve_session(request: Request, db: Session) -> tuple[User | None, UserSession | None]:
    token = request.cookies.get(COOKIE_NAME, "")
    if not token:
        return None, None
    session = db.query(UserSession).filter(
        UserSession.token_hash == _token_hash(token),
        UserSession.revoked_at.is_(None),
    ).first()
    if not session or session.expires_at < datetime.now():
        return None, None
    user = db.query(User).filter(User.id == session.user_id, User.is_active.is_(True)).first()
    if not user:
        return None, None
    return user, session


def _check_csrf(request: Request, session: UserSession) -> None:
    token = request.headers.get("x-csrf-token", "")
    expected = str(session.csrf_token or "")
    if not token or not expected or not hmac.compare_digest(token, expected):
        write_audit(
            "csrf_failed", request=request, status="error",
            message=f"CSRF 校验失败: {request.method} {request.url.path}",
        )
        raise HTTPException(status_code=403, detail="CSRF 校验失败，请刷新页面后重试")


def require_user_basic(request: Request, db: Session = Depends(get_db)) -> User:
    """要求已登录；允许 must_change_password 用户访问改密/登出。"""
    user, session = resolve_session(request, db)
    if not user or not session:
        write_audit(
            "unauthorized", request=request, status="error",
            message=f"未登录访问: {request.method} {request.url.path}",
        )
        raise HTTPException(status_code=401, detail="请先登录")
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        _check_csrf(request, session)
    request.state.user = user
    request.state.session = session
    return user


def require_user(request: Request, db: Session = Depends(get_db)) -> User:
    """普通业务接口：已登录且不能再是首次登录待改密状态。"""
    user = require_user_basic(request, db)
    if user.must_change_password:
        raise HTTPException(status_code=403, detail="请先修改初始密码")
    return user


def require_admin(request: Request, user: User = Depends(require_user), db: Session = Depends(get_db)) -> User:
    if user.role != "admin":
        write_audit(
            "forbidden", request=request, user=user, status="error",
            message=f"越权访问: {request.method} {request.url.path}",
        )
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user


# --------------------------------------------------------------------------
# 登录失败限流
# --------------------------------------------------------------------------
def _failure_key(request: Request, username: str) -> tuple[str, str]:
    return client_ip(request), str(username or "").strip().lower()


def login_is_blocked(request: Request, username: str) -> bool:
    key = _failure_key(request, username)
    now = time.time()
    with _failed_lock:
        hits = [t for t in _failed_logins.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        _failed_logins[key] = hits
        return len(hits) >= LOGIN_MAX_FAILURES


def record_login_failure(request: Request, username: str) -> None:
    key = _failure_key(request, username)
    now = time.time()
    with _failed_lock:
        hits = [t for t in _failed_logins.get(key, []) if now - t < LOGIN_WINDOW_SECONDS]
        hits.append(now)
        _failed_logins[key] = hits


def clear_login_failures(request: Request, username: str) -> None:
    with _failed_lock:
        _failed_logins.pop(_failure_key(request, username), None)


# --------------------------------------------------------------------------
# 用户管理
# --------------------------------------------------------------------------
def normalize_username(username: str) -> str:
    value = str(username or "").strip()
    if not USERNAME_RE.fullmatch(value):
        raise HTTPException(status_code=400, detail="姓名/账号需为 2-32 位汉字/字母/数字/_.-·")
    return value


def validate_role(role: str) -> str:
    value = str(role or "").strip()
    if value not in ROLES:
        raise HTTPException(status_code=400, detail="角色只能是 admin 或 user")
    return value


def create_user(
    db: Session,
    username: str,
    password: str,
    role: str = "user",
    must_change_password: bool = True,
) -> User:
    name = normalize_username(username)
    validate_password(password)
    validate_role(role)
    if db.query(User).filter(User.username == name).first():
        raise HTTPException(status_code=400, detail="用户名已存在")
    user = User(
        username=name,
        password_hash=hash_password(password),
        role=role,
        is_active=True,
        must_change_password=bool(must_change_password),
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def set_user_password(db: Session, user: User, password: str, must_change: bool = False) -> None:
    validate_password(password)
    user.password_hash = hash_password(password)
    user.must_change_password = bool(must_change)
    db.commit()
    db.refresh(user)


def user_to_dict(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "is_active": bool(user.is_active),
        "must_change_password": bool(user.must_change_password),
        "created_at": user.created_at.strftime("%Y-%m-%d %H:%M:%S") if user.created_at else "",
        "last_login_at": user.last_login_at.strftime("%Y-%m-%d %H:%M:%S") if user.last_login_at else "",
    }


def actor_snapshot(user: User | None) -> dict:
    if not user:
        return {}
    return {"user_id": user.id, "username": user.username, "role": user.role}


# --------------------------------------------------------------------------
# 审计日志
# --------------------------------------------------------------------------
def client_ip(request: Request | None) -> str:
    if not request:
        return ""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return (forwarded or (request.client.host if request.client else "") or "")[:100]


def request_id(request: Request | None) -> str:
    if not request:
        return ""
    rid = getattr(request.state, "request_id", "")
    if not rid:
        rid = uuid.uuid4().hex[:12]
        request.state.request_id = rid
    return rid


def _dump(value) -> str:
    if value in (None, "", [], {}):
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, default=str)[:8000]
    except Exception:  # noqa: BLE001
        return str(value)[:8000]


def write_audit(
    action: str,
    *,
    user: User | None = None,
    actor: dict | None = None,
    username: str = "",
    role: str = "",
    request: Request | None = None,
    drug_name: str = "",
    resource_type: str = "",
    resource_id: str = "",
    batch_id: str = "",
    status: str = "ok",
    message: str = "",
    row_count: int = 0,
    before=None,
    after=None,
    extra=None,
) -> None:
    """写一条审计日志。独立会话，审计失败不影响主业务。"""
    try:
        if actor:
            username = str(actor.get("username") or username)
            role = str(actor.get("role") or role)
            user_id = actor.get("user_id")
        elif user is not None:
            username = str(user.username or username)
            role = str(user.role or role)
            user_id = user.id
        else:
            user_id = None
        ip = client_ip(request)
        method = request.method if request else ""
        path = request.url.path if request else ""
        rid = request_id(request)
        with SessionLocal() as s:
            s.add(AuditLog(
                user_id=user_id,
                username=username[:100],
                role=role[:20],
                action=str(action)[:60],
                resource_type=str(resource_type or "")[:60],
                resource_id=str(resource_id or "")[:100],
                drug_name=str(drug_name or "")[:300],
                batch_id=str(batch_id or "")[:100],
                request_id=str(rid or "")[:80],
                ip=str(ip or "")[:100],
                method=method[:10],
                path=path[:300],
                status=str(status or "ok")[:20],
                message=str(message or "")[:2000],
                row_count=int(row_count or 0),
                before_json=_dump(before),
                after_json=_dump(after),
                extra_json=_dump(extra),
            ))
            s.commit()
    except Exception as exc:  # noqa: BLE001
        logger.warning("写审计日志失败 action=%s: %s", action, exc)


def audit_to_dict(row: AuditLog) -> dict:
    def parse(value):
        text = str(value or "")
        if not text:
            return None
        try:
            return json.loads(text)
        except Exception:  # noqa: BLE001
            return text

    return {
        "id": row.id,
        "created_at": row.created_at.strftime("%Y-%m-%d %H:%M:%S") if row.created_at else "",
        "user_id": row.user_id,
        "username": row.username or "",
        "role": row.role or "",
        "action": row.action or "",
        "resource_type": row.resource_type or "",
        "resource_id": row.resource_id or "",
        "drug_name": row.drug_name or "",
        "batch_id": row.batch_id or "",
        "request_id": row.request_id or "",
        "ip": row.ip or "",
        "method": row.method or "",
        "path": row.path or "",
        "status": row.status or "",
        "message": row.message or "",
        "row_count": int(row.row_count or 0),
        "before": parse(row.before_json),
        "after": parse(row.after_json),
        "extra": parse(row.extra_json),
    }
