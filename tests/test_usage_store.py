"""usage_store 的离线测试：内存 SQLite，不碰真实库。"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import usage_store
from models import Base


@pytest.fixture()
def memory_db(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    monkeypatch.setattr(usage_store, "engine", engine)
    monkeypatch.setattr(usage_store, "SessionLocal", sessionmaker(bind=engine, autoflush=False, autocommit=False))
    monkeypatch.setattr(usage_store, "_tables_ready", True)
    return engine


def test_deepseek_peak_and_offpeak():
    at_peak = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)      # 周一忙时
    at_off = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)      # 周一错峰
    peak = usage_store.estimate_cost("deepseek", "deepseek-flash", 1_000_000, 1_000_000, at=at_peak)
    off = usage_store.estimate_cost("deepseek", "deepseek-flash", 1_000_000, 1_000_000, at=at_off)
    assert peak == pytest.approx(10.63)
    assert off == pytest.approx(peak / 2)


def test_deepseek_cache_discount():
    at_peak = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)
    cost = usage_store.estimate_cost(
        "deepseek", "deepseek-flash", 1_000_000, 0, cached_tokens=400_000, at=at_peak
    )
    assert cost == pytest.approx(1.2952)


def test_qwen_flat_and_tiered_prices():
    assert usage_store.estimate_cost("qwen", "qwen3.8-flash", 1_000_000, 1_000_000) == pytest.approx(3.5)
    assert usage_store.estimate_cost("qwen", "qwen3.7-flash", 20_000, 10_000) == pytest.approx(0.012)
    assert usage_store.estimate_cost("qwen", "qwen3.7-flash", 100_000, 10_000) == pytest.approx(0.084)


def test_model_snapshot_suffix_is_canonicalized():
    assert usage_store.estimate_cost("qwen", "qwen3.8-flash-2026-01-01", 1_000_000, 0) == pytest.approx(0.8)


def test_unknown_model_returns_none():
    assert usage_store.estimate_cost("deepseek", "no-such-model", 1000, 1000) is None


def test_record_and_summary(memory_db):
    usage_store.record_llm(
        stage="extract", provider="deepseek", model="deepseek-flash",
        prompt_tokens=1_000_000, completion_tokens=1_000_000, drug="测试药",
    )
    usage_store.record_search(query="测试药 获批", provider="deepseek", result_count=3, drug="测试药")
    summary = usage_store.cost_summary(days=7)
    assert summary["totals"]["llm_calls"] == 1
    assert summary["totals"]["searches"] == 1
    assert summary["totals"]["search_cny"] == pytest.approx(0.0053)
    assert summary["totals"]["llm_cny"] > 0
    assert summary["by_drug"][0]["drug"] == "测试药"
    assert usage_store.recent_usage(limit=5)["llm"][0]["stage"] == "extract"


def test_scene_is_recorded_for_disease_and_drug(memory_db):
    from models import SearchUsage

    token = usage_store.set_scene("disease")
    try:
        usage_store.record_search(
            query="哮喘 诊疗指南 临床表现 诊断 治疗 用药",
            provider="deepseek", result_count=3,
        )
    finally:
        usage_store.reset_scene(token)
    usage_store.record_search(query="测试药 获批", provider="deepseek", result_count=3, drug="测试药")
    usage_store.record_llm(
        stage="disease_search", provider="deepseek", model="deepseek-chat",
        prompt_tokens=1000, completion_tokens=100, drug="",
    )
    with usage_store.SessionLocal() as session:
        rows = session.query(SearchUsage).order_by(SearchUsage.id).all()
        assert [(row.scene, row.drug) for row in rows] == [("disease", ""), ("drug", "测试药")]


def test_daily_stats_split_drug_and_disease_queries_and_average_cost(memory_db):
    from datetime import timedelta
    from auth_routes import _bounds, _summarize
    from models import AuditLog, LlmUsage, SearchUsage

    day = datetime.now().date()
    now = datetime.combine(day, datetime.min.time()) + timedelta(hours=12)
    start, end = _bounds(day)
    with usage_store.SessionLocal() as session:
        session.add_all([
            AuditLog(action="query", drug_name="测试药", created_at=now, status="ok"),
            LlmUsage(drug="测试药", scene="drug", stage="extract", cost_cny=0.02, status="ok", created_at=now),
            LlmUsage(drug="", scene="disease", stage="disease_search", cost_cny=0.03, status="ok", created_at=now),
            # 疾病完整性复核属于疾病费用，不能被算进药品费用。
            LlmUsage(drug="", scene="", stage="disease_search_audit", cost_cny=0.01, status="ok", created_at=now),
            SearchUsage(drug="测试药", scene="drug", query="测试药 获批", cost_cny=0.01, status="ok", created_at=now),
            # 旧数据没有 scene/drug：按原来的疾病检索查询特征归到疾病。
            SearchUsage(drug="", scene="", query="哮喘 诊疗指南 临床表现 诊断 治疗 用药", cost_cny=0.02, status="ok", created_at=now),
            # 旧药品搜索没有药名标记，仍应按药品费用统计。
            SearchUsage(drug="", scene="", query="韦瑞德 商品名 通用名 成分 说明书", cost_cny=0.01, status="ok", created_at=now),
            AuditLog(action="login_failed", username="错误用户", status="error", created_at=now),
            AuditLog(action="forbidden", username="错误用户", status="error", created_at=now),
            AuditLog(action="approve", username="测试用户", status="error", created_at=now),
        ])
        session.commit()
        summary = _summarize(session, start, end)
    assert summary["queries"] == summary["drug_queries"] + summary["disease_queries"] == 2
    assert summary["drug_queries"] == 1
    assert summary["disease_queries"] == 1
    assert summary["cost_cny"] == pytest.approx(0.10)
    assert summary["drug_cost_cny"] == pytest.approx(0.04)
    assert summary["disease_cost_cny"] == pytest.approx(0.06)
    assert summary["avg_drug_cost_cny"] == pytest.approx(0.04)
    assert summary["avg_disease_cost_cny"] == pytest.approx(0.06)
    assert summary["errors"] == 1
    assert summary["login_failed"] == 1
    assert summary["unauthorized"] == 1
    assert summary["login_abnormal"] == 2
