"""管理员统计：人工修率/准确率代理指标。"""
from types import SimpleNamespace

from auth_routes import _manual_and_approved_field_counts


def _audit(action, *, request_id="", resource_type="drug", resource_id="", before="", after="", extra="", status="ok"):
    return SimpleNamespace(
        id=1, action=action, status=status, request_id=request_id,
        resource_type=resource_type, resource_id=resource_id, drug_name="",
        before_json=before, after_json=after, extra_json=extra,
    )


def test_manual_and_approved_field_counts_deduplicates_and_ignores_system_fields():
    drug_after = (
        '{"id": 1, "generic_name": "测试药", "brand_name": "新品牌", "manufacturer": "厂家", '
        '"status": "APPROVED", "updated_at": "2026-01-01"}'
    )
    rows = [
        _audit("drug_create", request_id="r1", resource_id="1", after=drug_after),
        _audit("approve", request_id="r1", resource_id="1"),
        _audit(
            "drug_update", resource_id="1",
            before='{"generic_name":"测试药","brand_name":"旧品牌","status":"DRAFT"}',
            after='{"generic_name":"测试药","brand_name":"新品牌","status":"APPROVED"}',
        ),
        _audit("drug_update", resource_id="1", before='{"brand_name":"旧品牌"}', after='{"brand_name":"新品牌"}'),
        _audit(
            "disease_create", resource_type="disease", resource_id="D9999",
            after='{"疾病ID":"D9999","疾病名称":"测试病","疾病简介":"简介","审核状态":"待审核","备注":"x","患者分层就诊原因":"旧字段"}',
        ),
    ]
    manual_fields, approved_fields, approved_records = _manual_and_approved_field_counts(None, rows)
    assert manual_fields == 1
    assert approved_fields == 5
    assert approved_records == 2
