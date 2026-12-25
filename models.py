from sqlalchemy import Column, Integer, String, Float, Text, DateTime, Boolean, JSON, Index
from sqlalchemy.orm import declarative_base
from datetime import datetime

Base = declarative_base()

class Drug(Base):
    __tablename__ = "drugs"
    
    id = Column(Integer, primary_key=True, autoincrement=True)
    
    generic_name = Column(String(200), index=True, nullable=False, default="")
    brand_name = Column(String(200), index=True, nullable=False, default="")
    manufacturer = Column(String(300), nullable=False, default="")
    drug_type = Column(String(200), default="")
    origin_type = Column(String(50), default="") 

    registration_category = Column(String(100), default="")

    indication_short = Column(String(300), nullable=False, default="")
    indication_subtype = Column(String(300), default="")
    indication_full = Column(Text, default="")
    approval_country = Column(String(50), default="中国")
    
    china_approval_date = Column(String(100), default="")          # 药品上市时间
    indication_approval_date = Column(String(100), default="")     # 适应症获批时间
    indication_approval_source = Column(String(500), default="")   # 获批时间来源 URL（外部数据必须留源）
    drug_insurance_date = Column(String(100), default="")          # 药品（通用名）最早进医保时间
    indication_insurance_date = Column(String(100), default="")    # 适应症进医保时间/兼容字段
    insurance_status_text = Column(String(200), default="")        # 例如：2021年进入，2026年退出

    guideline_name = Column(String(300), default="")
    guideline_recommendation = Column(Text, default="")

    dosage = Column(Text, default="")
    dosage_single = Column(String(100), default="")
    frequency = Column(String(100), default="")
    duration = Column(Text, default="")
    route = Column(String(100), default="")

    dosage_form = Column(String(100), default="")
    specification = Column(String(100), default="")
    packaging_spec = Column(String(500), default="")

    insurance_category = Column(String(100), default="")
    insurance_restriction = Column(Text, default="")

    price_market = Column(String(300), default="")
    price_insurance = Column(String(200), default="")   # 医保支付标准
    origin_region = Column(String(10), default="")      # 国产 / 进口
    # 👇 彻底移除 market_data (JSON) 字段
    nhsa_pdf_url = Column(String(500), default="")
    nhsa_ppt_url = Column(String(500), default="")
    manual_url = Column(String(500), default="")      # CDE 上市药品信息·说明书详情页
    data_note = Column(String(300), default="")       # 数据来源说明（如「上市时间较早，仅返回进口原研药信息」）
    data_source = Column(String(500), default="")     # 上市时间等关键字段的来源链接
    fetch_time = Column(String(50), default="")

    status = Column(String(20), default="MACHINE")
    manual_locked_fields = Column(JSON, default=list)
    is_deleted = Column(Boolean, default=False, index=True)

    created_at = Column(DateTime, default=datetime.now)
    # 入库时间：只在“入库”那一刻写；后续补全/重查补字段不刷新
    updated_at = Column(DateTime, default=datetime.now)


class Disease(Base):
    """疾病信息。字段名按业务最终表头保留中文，代码里用英文属性名访问。"""
    __tablename__ = "diseases"

    disease_id = Column("疾病ID", String(64), primary_key=True)
    disease_code = Column("疾病编码", String(100), unique=True, nullable=True)
    icd11_code = Column("ICD-11编码", String(100), default="")
    disease_name = Column("疾病名称", String(300), nullable=False, default="")
    aliases = Column("疾病别名", Text, default="")
    abbreviation = Column("英文缩写", String(200), default="")
    category = Column("疾病大类", String(200), default="")
    summary = Column("疾病简介", Text, default="")
    drug_pdf_disease_info_1 = Column("药品申报信息中提及疾病信息1", Text, default="")
    drug_pdf_disease_info_2 = Column("药品申报信息中提及疾病信息2", Text, default="")
    drug_pdf_disease_info_3 = Column("药品申报信息中提及疾病信息3", Text, default="")
    stages = Column("疾病分期", Text, default="")
    subtypes = Column("疾病分型", Text, default="")
    subtype_proportions = Column("分型占比", Text, default="")
    symptoms = Column("疾病症状", Text, default="")
    departments = Column("主要接诊科室", Text, default="")
    comorbidities = Column("常见合并症", Text, default="")
    diagnosis = Column("疾病确诊方式", Text, default="")
    diagnostic_equipment = Column("确诊所需设备/检查", Text, default="")
    visit_reasons = Column("患者分层就诊原因", Text, default="")
    visit_reason_source = Column("患者分层就诊原因来源", Text, default="")
    preferred_hospital_types = Column("优先就诊医院类型", Text, default="")
    has_special_institution = Column("是否存在特定机构开展", Integer, nullable=True)
    special_institution_note = Column("特定机构说明/备注", Text, default="")
    high_risk_population = Column("高发人群/年龄", Text, default="")
    high_risk_regions = Column("高发地区/省份", Text, default="")
    high_risk_seasons = Column("高发季节", String(300), default="")
    treatment_methods = Column("主要治疗方式", Text, default="")
    treatment_plan = Column("治疗方案", Text, default="")
    treatment_drugs = Column("治疗药品名称", Text, default="")
    treatment_surgeries = Column("治疗手术名称", Text, default="")
    treatment_duration = Column("治疗周期", String(500), default="")
    visit_frequency = Column("就诊频率", String(300), default="")
    prevention_followup = Column("预防/随访", Text, default="")
    prevalence = Column("患病率", String(200), default="")
    annual_incidence = Column("年发病率", String(200), default="")
    stat_year = Column("统计年份", String(100), default="")
    stat_scope = Column("统计口径/地区", String(300), default="")
    national_cases = Column("全国发病人数", Integer, nullable=True)
    national_patients = Column("全国患病人数", Integer, nullable=True)
    national_surgeries = Column("全国手术量", Integer, nullable=True)
    national_hospitalizations = Column("全国住院人数", Integer, nullable=True)
    national_visit_rate = Column("全国就诊率", String(200), default="")
    diagnosis_rate = Column("诊断率", String(200), default="")
    estimated_annual_visit_patients = Column("预估全国年就诊患者量", Integer, nullable=True)
    patient_volume_unit = Column("患者量单位（人/万）", String(50), default="")
    source_name = Column("来源名称", String(300), default="")
    source_url = Column("来源URL", Text, default="")
    review_status = Column("审核状态", String(30), default="待审核")
    updated_time = Column("更新时间", DateTime, default=datetime.now)
    note = Column("备注", Text, default="")

    created_at = Column(DateTime, default=datetime.now)
    created_by = Column(String(100), default="")
    updated_by = Column(String(100), default="")

    __table_args__ = (
        Index("ix_diseases_name", "疾病名称"),
        Index("ix_diseases_category", "疾病大类"),
        Index("ix_diseases_review_status", "审核状态"),
        Index("ix_diseases_icd11", "ICD-11编码"),
    )


class DiseaseDisplaySnapshot(Base):
    """疾病检索结果的展示快照（不属于 48 个业务字段）。"""
    __tablename__ = "disease_display_snapshots"

    disease_id = Column(String(64), primary_key=True)
    snapshot_json = Column(Text, nullable=False, default="{}")
    # 只有点击“更新”重新检索并覆盖资料时才写；初次保存为空
    refreshed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now)


class LlmUsage(Base):
    """每次 LLM 调用一条（含失败尝试），用于成本核算与回归复盘。"""
    __tablename__ = "llm_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, default=datetime.now, index=True)
    drug = Column(String(200), default="", index=True)
    scene = Column(String(20), default="", index=True)
    stage = Column(String(50), default="", index=True)
    provider = Column(String(50), default="")
    model = Column(String(100), default="", index=True)
    thinking = Column(Boolean, default=False)
    attempt = Column(Integer, default=1)
    prompt_tokens = Column(Integer, default=0)
    completion_tokens = Column(Integer, default=0)
    reasoning_tokens = Column(Integer, default=0)
    cached_tokens = Column(Integer, default=0)
    latency_ms = Column(Integer, default=0)
    cost_cny = Column(Float, nullable=True)
    status = Column(String(20), default="ok")
    error = Column(Text, default="")
    snapshot_key = Column(String(64), default="")


class SearchUsage(Base):
    """每次网页搜索一条。DeepSeek 只对成功且有结果的请求计费。"""
    __tablename__ = "search_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, default=datetime.now, index=True)
    drug = Column(String(200), default="", index=True)
    scene = Column(String(20), default="", index=True)
    query = Column(Text, default="")
    provider = Column(String(50), default="")
    result_count = Column(Integer, default=0)
    latency_ms = Column(Integer, default=0)
    cost_cny = Column(Float, nullable=True)
    status = Column(String(20), default="ok")
    snapshot_key = Column(String(64), default="")


class Feedback(Base):
    __tablename__ = "feedback"
    id = Column(Integer, primary_key=True, autoincrement=True)
    type = Column(String(50))
    drug = Column(String(200))
    indication = Column(String(300))
    field = Column(String(100))
    current = Column(Text)
    correct = Column(Text)
    missing_type = Column(String(100))
    description = Column(Text)
    source = Column(String(500))
    time = Column(String(50))
    created_at = Column(DateTime, default=datetime.now)


class User(Base):
    """系统账号。管理员 / 普通员工两级。"""
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(100), unique=True, index=True, nullable=False)
    password_hash = Column(String(500), nullable=False)
    role = Column(String(20), nullable=False, default="user")  # admin / user
    is_active = Column(Boolean, nullable=False, default=True)
    must_change_password = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.now)
    last_login_at = Column(DateTime, nullable=True)


class UserSession(Base):
    """登录会话。Cookie 里放随机 token，库里只存 token 的哈希。"""
    __tablename__ = "user_sessions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, index=True, nullable=False)
    token_hash = Column(String(128), unique=True, index=True, nullable=False)
    csrf_token = Column(String(128), nullable=False, default="")
    created_at = Column(DateTime, default=datetime.now)
    last_seen_at = Column(DateTime, default=datetime.now)
    expires_at = Column(DateTime, nullable=False)
    ip = Column(String(100), default="")
    user_agent = Column(String(500), default="")
    revoked_at = Column(DateTime, nullable=True)


class AuditLog(Base):
    """业务审计日志。只追加，管理员可查看/导出。"""
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, default=datetime.now, index=True)
    user_id = Column(Integer, nullable=True, index=True)
    username = Column(String(100), default="", index=True)
    role = Column(String(20), default="")
    action = Column(String(60), nullable=False, index=True)
    resource_type = Column(String(60), default="")
    resource_id = Column(String(100), default="")
    drug_name = Column(String(300), default="")
    batch_id = Column(String(100), default="", index=True)
    request_id = Column(String(80), default="")
    ip = Column(String(100), default="")
    method = Column(String(10), default="")
    path = Column(String(300), default="")
    status = Column(String(20), default="ok")
    message = Column(Text, default="")
    row_count = Column(Integer, default=0)
    before_json = Column(Text, default="")
    after_json = Column(Text, default="")
    extra_json = Column(Text, default="")
