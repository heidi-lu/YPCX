import logging
import os

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import sessionmaker
from config import DATABASE_URL
from models import Base

logger = logging.getLogger(__name__)

# 确保路径正确
engine = create_engine(
    DATABASE_URL,
    echo=False,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)

# SQLite 开启 WAL，缓解并发写 database is locked
if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
        finally:
            cursor.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

def init_db():
    # 用 logger 而不是 print：print 的中文/emoji 在 GBK 控制台会抛 UnicodeEncodeError，
    # 在 Windows 上会把 FastAPI 的 startup 直接打断（已实测）。
    logger.info("[DB] 开始检查并初始化数据库表...")
    try:
        # 核心建表逻辑
        Base.metadata.create_all(engine)

        # 验证表是否真的存在
        inspector = inspect(engine)
        tables = inspector.get_table_names()
        logger.info("[DB] 初始化完成，当前数据库包含表: %s", tables)

        if "drugs" not in tables:
            logger.error("[DB] 严重警告：'drugs' 表未能成功创建！请检查 models.py 的 Base 导入是否正确。")
        else:
            cols = [c['name'] for c in inspector.get_columns('drugs')]
            if "approval_year" in cols:
                with engine.begin() as conn:
                    conn.execute(text("ALTER TABLE drugs DROP COLUMN approval_year"))
                cols = [c for c in cols if c != "approval_year"]
                logger.info("[DB] 已删除废弃字段 approval_year")
            for _col, _ddl in (
                ("insurance_status_text", "ALTER TABLE drugs ADD COLUMN insurance_status_text VARCHAR(200) DEFAULT ''"),
                ("price_insurance", "ALTER TABLE drugs ADD COLUMN price_insurance VARCHAR(200) DEFAULT ''"),
                ("origin_region", "ALTER TABLE drugs ADD COLUMN origin_region VARCHAR(10) DEFAULT ''"),
                ("indication_approval_source", "ALTER TABLE drugs ADD COLUMN indication_approval_source VARCHAR(500) DEFAULT ''"),
                ("drug_insurance_date", "ALTER TABLE drugs ADD COLUMN drug_insurance_date VARCHAR(100) DEFAULT ''"),
                ("manual_url", "ALTER TABLE drugs ADD COLUMN manual_url VARCHAR(500) DEFAULT ''"),
                ("data_note", "ALTER TABLE drugs ADD COLUMN data_note VARCHAR(300) DEFAULT ''"),
                ("data_source", "ALTER TABLE drugs ADD COLUMN data_source VARCHAR(500) DEFAULT ''"),
            ):
                if _col not in cols:
                    with engine.begin() as conn:
                        conn.execute(text(_ddl))
                    logger.info("[DB] 已补充字段 %s", _col)
            logger.info("[DB] 'drugs' 表字段数: %s", len(cols))
            if "manual_locked_fields" not in cols:
                logger.warning("[DB] 警告：缺少新字段 manual_locked_fields，可能使用了旧代码！")
        if "diseases" in tables:
            disease_cols = [c["name"] for c in inspector.get_columns("diseases")]
            if "患者就诊旅程" not in disease_cols:
                with engine.begin() as conn:
                    conn.execute(text('ALTER TABLE diseases ADD COLUMN "患者就诊旅程" TEXT DEFAULT \'\''))
                logger.info("[DB] 已为 diseases 表补充字段 患者就诊旅程")
    except Exception as e:
        logger.error("[DB] 初始化表失败: %s", e)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
