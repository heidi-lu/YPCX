"""测试用固定开关：不让本地 .env 的 LLM 试点配置影响离线用例。"""
import os
import pytest

os.environ["INDICATION_MODE"] = "regex"
os.environ["INDICATION_DICTS"] = "on"
os.environ["INSURANCE_ALIASES"] = "on"
os.environ["LLM_OVERWRITE_APPROVED"] = "0"
os.environ["LLM_INDICATION_THINKING"] = "0"


@pytest.fixture(autouse=True)
def cleanup_testclient_audit_logs():
    """TestClient 的审计日志只属于测试，不留在正式管理员后台。"""
    yield
    try:
        from db import SessionLocal
        from models import AuditLog
        with SessionLocal() as session:
            session.query(AuditLog).filter(AuditLog.ip == "testclient").delete(synchronize_session=False)
            session.commit()
    except Exception:
        pass
