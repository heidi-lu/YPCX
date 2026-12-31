"""疾病信息接口的定向测试。使用真实库但只清理自己的 PYTEST_ 数据。"""
from __future__ import annotations

import json
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

import main
from db import SessionLocal
from disease_schema import HEADERS
from models import AuditLog, Disease, DiseaseDisplaySnapshot, User, UserSession

ADMIN = "pytest_disease_admin"
PASSWORD = "pytest-pass-123"
PREFIX = "PYTEST_DISEASE_"
XLSX_MEDIA = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _cleanup_all():
    with SessionLocal() as session:
        ids = [user.id for user in session.query(User).filter(User.username.like("pytest_disease_%")).all()]
        if ids:
            session.query(UserSession).filter(UserSession.user_id.in_(ids)).delete(synchronize_session=False)
        session.query(User).filter(User.id.in_(ids)).delete(synchronize_session=False)
        disease_ids = [row.disease_id for row in session.query(Disease).filter(Disease.disease_name.like(f"{PREFIX}%")).all()]
        if disease_ids:
            session.query(DiseaseDisplaySnapshot).filter(
                DiseaseDisplaySnapshot.disease_id.in_(disease_ids)
            ).delete(synchronize_session=False)
        session.query(Disease).filter(Disease.disease_name.like(f"{PREFIX}%")).delete(synchronize_session=False)
        session.query(AuditLog).filter(AuditLog.username.like("pytest_disease_%")).delete(synchronize_session=False)
        session.commit()


@pytest.fixture(scope="module")
def admin_client():
    import auth

    _cleanup_all()
    with TestClient(main.app) as client:
        with SessionLocal() as session:
            auth.create_user(session, ADMIN, PASSWORD, "admin", must_change_password=False)
        login = client.post("/auth/login", json={"username": ADMIN, "password": PASSWORD})
        assert login.status_code == 200, login.text
        client.headers.update({"X-CSRF-Token": login.json()["csrf_token"]})
        yield client
    _cleanup_all()


def test_disease_crud_search_export_template(admin_client):
    name = f"{PREFIX}高血压"
    payload = {
        "疾病名称": name,
        "疾病编码": f"{name}_code",
        "疾病别名": "原发性高血压, 高血压病",
        "英文缩写": "HTN",
        "疾病大类": "心血管系统疾病",
        "疾病分期": "1期、2期",
        "分型占比": "1型 60%；2型 40%",
        "疾病症状": "头晕、头痛",
        "疾病确诊方式": "结合病史和检查",
        "确诊所需设备/检查": "血压计；心电图",
        "患者就诊旅程": "三级医院：确诊→手术→随访；二级医院：随访",
        "优先就诊医院类型": "三级综合医院；心血管专科医院",
        "主要治疗方式": "药物治疗、生活方式干预",
        "治疗方案": "早期以生活方式干预和药物治疗为主",
        "治疗手术名称": "介入手术",
        "是否存在特定机构开展": "是",
        "全国发病人数": "12,345",
        "全国患病人数": "2.5万",
        "患病率": "约 20%",
        "统计年份": "2024",
        "患者量": "50万人",
        "审核状态": "待审核",
        "备注": "定向测试",
    }
    response = admin_client.post("/diseases", json=payload)
    assert response.status_code == 200, response.text
    created = response.json()
    assert list(created) == HEADERS
    assert created["疾病ID"].startswith("D")
    assert created["疾病别名"] == "原发性高血压；高血压病"
    assert created["疾病症状"] == "头晕；头痛"
    assert created["分型占比"] == "1型 60%；2型 40%"
    assert created["确诊所需设备/检查"] == "血压计；心电图"
    assert created["患者就诊旅程"] == "三级医院：确诊→手术→随访；二级医院：随访"
    assert "患者分层就诊原因" not in created
    assert "患者分层就诊原因来源" not in created
    assert created["优先就诊医院类型"] == "三级综合医院；心血管专科医院"
    assert created["英文缩写"] == "HTN"
    assert "ICD-11编码" not in created
    assert "来源名称" not in created and "来源URL" not in created
    assert created["主要治疗方式"] == "药物治疗；生活方式干预"
    assert created["治疗方案"] == "早期以生活方式干预和药物治疗为主"
    assert created["治疗手术名称"] == "介入手术"
    assert created["是否存在特定机构开展"] == "是"
    assert created["全国发病人数"] == "1.2345万人"
    assert created["全国患病人数"] == "2.5万人"
    assert created["患者量"] == "50万人"
    disease_id = created["疾病ID"]

    single = admin_client.get(f"/diseases/{disease_id}")
    assert single.status_code == 200, single.text
    assert single.json()["疾病名称"] == name

    listing = admin_client.get("/diseases", params={"q": "高血压病"})
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["total"] == 1
    assert body["items"][0]["疾病ID"] == disease_id

    by_category = admin_client.get("/diseases", params={"category": "心血管系统疾病"})
    assert by_category.status_code == 200
    assert any(item["疾病ID"] == disease_id for item in by_category.json()["items"])

    patched = admin_client.patch(f"/diseases/{disease_id}", json={
        "审核状态": "已通过",
        "疾病别名": "高血压,HTN",
    })
    assert patched.status_code == 200, patched.text
    assert patched.json()["审核状态"] == "已通过"
    assert patched.json()["疾病别名"] == "高血压；HTN"

    exported = admin_client.get("/diseases/export", params={"format": "xlsx", "q": name})
    assert exported.status_code == 200, exported.text
    assert exported.headers["content-type"].startswith(XLSX_MEDIA)
    workbook = load_workbook(BytesIO(exported.content))
    sheet = workbook.active
    assert [cell.value for cell in sheet[1]] == HEADERS
    assert sheet.max_row == 2
    assert sheet.cell(row=2, column=HEADERS.index("疾病名称") + 1).value == name
    workbook.close()

    template = admin_client.get("/diseases/template")
    assert template.status_code == 200
    template_book = load_workbook(BytesIO(template.content))
    assert [cell.value for cell in template_book.active[1]] == HEADERS
    assert template_book.active.max_row == 1
    template_book.close()

    deleted = admin_client.delete(f"/diseases/{disease_id}")
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] == disease_id
    assert admin_client.get(f"/diseases/{disease_id}").status_code == 404


def test_disease_import_json_and_xlsx(admin_client):
    rows = [
        {
            "疾病名称": f"{PREFIX}糖尿病",
            "疾病编码": f"{PREFIX}DM_CODE",
            "疾病别名": "消渴,DM",
            "全国患病人数": "1.2亿",
        },
    ]
    imported = admin_client.post("/diseases/import", json={"rows": rows})
    assert imported.status_code == 200, imported.text
    result = imported.json()
    assert result["created"] == 1, result
    assert result["updated"] == 0
    assert result["errors"] == []

    updated = admin_client.post("/diseases/import", json={"rows": [{
        "疾病编码": f"{PREFIX}DM_CODE",
        "审核状态": "已通过",
        "备注": "导入更新",
    }]})
    assert updated.status_code == 200, updated.text
    assert updated.json()["updated"] == 1
    assert updated.json()["created"] == 0

    found = admin_client.get("/diseases", params={"q": f"{PREFIX}糖尿病"}).json()
    assert found["total"] == 1
    assert found["items"][0]["审核状态"] == "已通过"
    assert found["items"][0]["全国患病人数"] == "1.2亿人"

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(HEADERS)
    row = {header: "" for header in HEADERS}
    row.update({
        "疾病名称": f"{PREFIX}肺炎",
        "疾病编码": f"{PREFIX}PN_CODE",
        "疾病分型": "细菌性、病毒性",
    })
    sheet.append([row[header] for header in HEADERS])
    buffer = BytesIO()
    workbook.save(buffer)
    xlsx_response = admin_client.post(
        "/diseases/import",
        content=buffer.getvalue(),
        headers={"Content-Type": XLSX_MEDIA},
    )
    assert xlsx_response.status_code == 200, xlsx_response.text
    assert xlsx_response.json()["created"] == 1

    csv_response = admin_client.get("/diseases/export", params={"format": "csv", "q": PREFIX})
    assert csv_response.status_code == 200, csv_response.text
    text = csv_response.content.decode("utf-8-sig")
    assert "疾病名称" in text
    assert f"{PREFIX}糖尿病" in text


def test_disease_permissions(admin_client):
    anonymous = TestClient(main.app)
    assert anonymous.get("/diseases").status_code == 401

    import auth
    username = "pytest_disease_user"
    password = "pytest-pass-123"
    with SessionLocal() as session:
        user = auth.create_user(session, username, password, "user", must_change_password=False)
        user_id = user.id
    try:
        user_client = TestClient(main.app)
        login = user_client.post("/auth/login", json={"username": username, "password": password})
        assert login.status_code == 200, login.text
        user_client.headers.update({"X-CSRF-Token": login.json()["csrf_token"]})
        assert user_client.get("/diseases").status_code == 200
        denied = user_client.post("/diseases", json={"疾病名称": f"{PREFIX}无权限"})
        assert denied.status_code == 403
        denied_import = user_client.post("/diseases/import", json={"rows": []})
        assert denied_import.status_code == 403
    finally:
        with SessionLocal() as session:
            session.query(UserSession).filter(UserSession.user_id == user_id).delete(synchronize_session=False)
            session.query(User).filter(User.id == user_id).delete(synchronize_session=False)
            session.query(AuditLog).filter(AuditLog.username == username).delete(synchronize_session=False)
            session.commit()


def test_disease_display_snapshot_lookup_and_refresh(admin_client, monkeypatch):
    import disease_routes

    name = f"{PREFIX}EGPA"
    fields = {header: "" for header in HEADERS}
    fields.update({
        "疾病名称": name,
        "疾病别名": "EGTEST别名,嗜酸性肉芽肿性多血管炎",
        "英文缩写": "EGTST",
        "疾病编码": f"{name}_code",
        "疾病简介": "旧简介",
        "治疗方案": "旧方案文本S1",
        "治疗药品名称": "糖皮质激素；美泊利珠单抗",
        "审核状态": "已通过",
        "备注": "人工备注不能丢",
    })
    snapshot = {
        "field_sources": {"疾病简介": ["S1"], "治疗方案": ["S1"], "治疗药品名称": ["S1"]},
        "field_variants": {"治疗方案": [{"text": "旧方案文本S1", "sources": ["S1"]}]},
        "epidemiology": [{"患病率": "15.27/百万", "统计口径": "EGPA", "source_ids": ["S1"]}],
        "code_match": {"name": "EGPA", "matched_field": "疾病名称"},
        "sources": [
            {"id": "S1", "title": "旧指南", "url": "https://example.com/guide", "kind": "web_search",
             "date": "2026-12-01", "content_hash": "hash-old"},
            {"id": "S4", "title": "稳定来源", "url": "https://example.com/stable", "kind": "web_search",
             "date": "2026-11-01", "content_hash": "stable-hash"},
            {"id": "S5", "title": "消失来源", "url": "https://example.com/removed", "kind": "web_search",
             "date": "2026-10-01", "content_hash": "removed-hash"},
        ],
        "warnings": ["测试提示"],
        "filled_count": 6,
        "elapsed_ms": 1234,
        "generated_at": "2026-12-24 17:00:00",
        "model": "test-model",
    }
    response = admin_client.post("/diseases", json={"fields": fields, "display_snapshot": snapshot})
    assert response.status_code == 200, response.text
    created = response.json()
    assert list(created) == HEADERS
    disease_id = created["疾病ID"]

    detail = admin_client.get(f"/diseases/{disease_id}").json()
    assert detail["display_snapshot"]["sources"][0]["url"] == "https://example.com/guide"
    assert detail["display_snapshot"]["epidemiology"][0]["source_ids"] == ["S1"]
    assert detail["display_snapshot"]["fields"]["疾病简介"] == "旧简介"

    for keyword in (name.lower(), "egtest别名", "egtst"):
        lookup = admin_client.get("/diseases/lookup", params={"name": keyword}).json()
        assert lookup["matched"] is True, keyword
        assert lookup["items"][0]["疾病ID"] == disease_id
    assert admin_client.get("/diseases/lookup", params={"name": "EGT"}).json()["matched"] is False

    legacy = admin_client.post("/diseases", json={**fields, "疾病名称": f"{name}旧记录", "疾病编码": f"{name}_legacy"})
    assert legacy.status_code == 200, legacy.text
    legacy_id = legacy.json()["疾病ID"]
    legacy_detail = admin_client.get(f"/diseases/{legacy_id}").json()
    assert legacy_detail["display_snapshot"] is None
    assert legacy_detail["refreshed_at"] == ""

    new_result = {
        "fields": {
            "疾病名称": name, "疾病大类": "呼吸系统疾病",
            "疾病简介": "更新后的简介",
            "治疗方案": "旧方案文本S1\n新的治疗方案：来自更新来源S1\n新来源方案S2\n旧日期新来源S3",
            "治疗药品名称": "糖皮质激素；美泊利珠单抗；新药B",
            "审核状态": "", "备注": "模型的新备注",
        },
        "field_sources": {"疾病简介": ["S1"], "治疗药品名称": ["S2"]},
        "field_variants": {
            "治疗方案": [
                {"text": "旧方案文本S1", "sources": ["S1"]},
                {"text": "新的治疗方案：来自更新来源S1", "sources": ["S1"]},
                {"text": "新来源方案S2", "sources": ["S2"]},
                {"text": "旧日期新来源S3", "sources": ["S3"]},
            ],
        },
        "epidemiology": [{"患病率": "20%", "统计口径": "EGPA", "source_ids": ["S2"]}],
        "code_match": None,
        "sources": [
            {"id": "S1", "title": "更新指南", "url": "https://example.com/guide", "kind": "web_search",
             "date": "2026-12-25", "content_hash": "hash-new"},
            {"id": "S2", "title": "新来源", "url": "https://example.com/newness", "kind": "web_search",
             "date": "2026-12-26", "content_hash": "hash-new2"},
            {"id": "S3", "title": "旧日期新来源", "url": "https://example.com/oldnew", "kind": "web_search",
             "date": "2025-01-01", "content_hash": "hash-old3"},
            {"id": "S4", "title": "稳定来源", "url": "https://example.com/stable", "kind": "web_search",
             "date": "2026-11-01", "content_hash": "stable-hash"},
        ],
        "warnings": [],
        "filled_count": 4,
        "elapsed_ms": 50,
        "generated_at": "2026-12-24 17:10:00",
        "model": "test-model",
    }
    monkeypatch.setattr(disease_routes, "run_disease_search", lambda *a, **k: new_result)
    refreshed = admin_client.post(f"/diseases/{disease_id}/refresh")
    assert refreshed.status_code == 200, refreshed.text
    updated = refreshed.json()
    assert updated["疾病简介"] == "更新后的简介"
    assert updated["疾病大类"] == "呼吸系统疾病"
    assert updated["治疗药品名称"] == "糖皮质激素；美泊利珠单抗；新药B"
    assert updated["审核状态"] == "已通过"
    assert updated["备注"] == "人工备注不能丢"
    assert updated["display_snapshot"]["sources"][1]["url"] == "https://example.com/newness"
    assert updated["refreshed_at"]
    changes = updated["display_snapshot"]["refresh_changes"]
    assert changes["schema_version"] == 2
    assert changes["changed_fields"] == ["疾病大类", "疾病简介", "治疗方案", "治疗药品名称"]
    assert changes["count"] == 4
    assert changes["changes"]["疾病大类"] == {"type": "added", "old": ""}
    assert changes["changes"]["疾病简介"] == {"type": "changed", "old": "旧简介"}
    assert changes["changes"]["治疗药品名称"] == {
        "type": "changed", "old": "糖皮质激素；美泊利珠单抗",
    }
    assert "审核状态" not in changes["changes"]
    assert "备注" not in changes["changes"]
    assert "更新时间" not in changes["changes"]

    source_changes = changes["source_changes"]
    assert [item["id"] for item in source_changes["updated"]] == ["S1"]
    assert source_changes["updated"][0]["reason"] == "content_hash_changed"
    assert [item["id"] for item in source_changes["removed"]] == ["S5"]
    new_by_id = {item["id"]: item for item in source_changes["new"]}
    assert new_by_id["S2"]["status"] == "new_source_recent"
    assert new_by_id["S3"]["status"] == "new_source_older"
    assert source_changes["unchanged_count"] == 1

    variant_updates = changes["variant_updates"]
    assert [(item["field"], item["variant_index"]) for item in variant_updates] == [
        ("治疗方案", 1), ("治疗方案", 2),
    ]
    assert [item["fresh_sources"][0]["status"] for item in variant_updates] == [
        "source_updated", "new_source_recent",
    ]
    assert [item["fresh_sources"][0]["date"] for item in variant_updates] == ["2026-12-25", "2026-12-26"]
    assert all("旧日期新来源S3" not in item["text"] for item in variant_updates)
    assert [item["field"] for item in changes["field_updates"]] == ["疾病简介", "治疗药品名称"]
    assert changes["statistics_changed"] is True
    assert changes["statistics_update"] is True
    assert changes["statistics_fresh_sources"] == ["S2"]
    assert changes["has_source_updates"] is True
    assert updated["refresh_changes"] == changes

    reloaded = admin_client.get(f"/diseases/{disease_id}").json()
    assert reloaded["display_snapshot"]["refresh_changes"]["variant_updates"] == variant_updates
    assert reloaded["display_snapshot"]["refresh_changes"]["schema_version"] == 2
    listing = admin_client.get("/diseases", params={"q": name}).json()["items"]
    listed = next(item for item in listing if item["疾病ID"] == disease_id)
    assert listed["refreshed_at"] == updated["refreshed_at"]

    manual = admin_client.patch(f"/diseases/{disease_id}", json={"疾病简介": "人工修订简介"})
    assert manual.status_code == 200, manual.text
    after_manual = admin_client.get(f"/diseases/{disease_id}").json()
    assert "refresh_changes" not in after_manual["display_snapshot"]
    assert "refresh_changes" not in after_manual

    exported = admin_client.post("/diseases/export-selected", json={"ids": [disease_id], "format": "xlsx"})
    assert exported.status_code == 200, exported.text
    workbook = load_workbook(BytesIO(exported.content))
    assert workbook.active.max_row == 2
    assert workbook.active.cell(row=2, column=HEADERS.index("疾病名称") + 1).value == name
    workbook.close()

    assert admin_client.delete(f"/diseases/{disease_id}").status_code == 200
    assert admin_client.delete(f"/diseases/{legacy_id}").status_code == 200


def test_atlas_generation_meta_exposes_think_model(admin_client):
    response = admin_client.get("/diseases/atlas/meta")
    assert response.status_code == 200, response.text
    assert response.json().get("model")


def test_refresh_changes_ignores_whitespace_and_system_fields():
    import disease_routes

    before = {header: "" for header in HEADERS}
    before.update({
        "疾病简介": " 旧简介 ",
        "更新时间": "2026-12-24 17:00:00",
        "审核状态": "待审核",
        "备注": "旧备注",
    })
    after = {
        **before,
        "疾病简介": "旧简介",
        "更新时间": "2026-12-28 10:00:00",
        "审核状态": "已通过",
        "备注": "新备注",
    }
    changes = disease_routes._build_refresh_changes(before, after)
    assert changes["schema_version"] == 2
    assert changes["changed_fields"] == []
    assert changes["count"] == 0
    assert changes["changes"] == {}
    assert changes["variant_updates"] == []
    assert changes["field_updates"] == []
    assert changes["has_source_updates"] is False


def test_refresh_changes_same_source_rewording_is_not_source_update():
    import disease_routes

    old_payload = {
        "sources": [{
            "id": "S1", "title": "旧来源", "url": "https://example.com/a",
            "date": "2026-12-01", "content_hash": "same-hash",
        }],
        "fields": {"疾病简介": "旧简介", "治疗方案": "旧方案", "治疗药品名称": "旧药A"},
        "field_variants": {"治疗方案": [{"text": "旧方案", "sources": ["S1"]}]},
        "epidemiology": [{"患病率": "1%", "统计口径": "测试人群", "source_ids": ["S1"]}],
        "generated_at": "2026-12-24 17:00:00",
    }
    result = {
        "sources": [{
            "id": "S1", "title": "旧来源", "url": "https://example.com/a",
            "date": "2026-12-01", "content_hash": "same-hash",
        }],
        "fields": {
            "疾病简介": "旧简介（重新抽取的改写）",
            "治疗方案": "旧方案，此次重新表述",
            "治疗药品名称": "旧药A；旧药B",
        },
        "field_sources": {"疾病简介": ["S1"], "治疗药品名称": ["S1"]},
        "field_variants": {"治疗方案": [{"text": "旧方案，此次重新表述", "sources": ["S1"]}]},
        "epidemiology": [{"患病率": "2%", "统计口径": "测试人群", "source_ids": ["S1"]}],
    }
    after = {**old_payload["fields"], **result["fields"]}
    changes = disease_routes._build_refresh_changes(
        old_payload["fields"], after, result=result, old_payload=old_payload,
    )
    assert changes["changed_fields"] == ["疾病简介", "治疗方案", "治疗药品名称"]
    assert changes["source_changes"]["updated"] == []
    assert changes["variant_updates"] == []
    assert changes["field_updates"] == []
    assert changes["statistics_changed"] is True
    assert changes["statistics_update"] is False
    assert changes["has_source_updates"] is False


def test_atlas_export_import_and_manual_save(admin_client):
    tree = {
        "branches": [
            {
                "label": "上皮性肿瘤",
                "detail": "按细胞类型分类",
                "pct": "90%",
                "children": [
                    {
                        "label": "浆液性肿瘤",
                        "detail": "",
                        "pct": "",
                        "children": [
                            {"label": "高级别浆液性癌", "detail": "", "pct": "70%-80%", "children": []},
                            {"label": "低级别浆液性癌", "detail": "", "pct": "5%-10%", "children": []},
                        ],
                    },
                    {"label": "子宫内膜样肿瘤", "detail": "", "pct": "10%-20%", "children": []},
                ],
            },
            {"label": "癌肉瘤", "detail": "", "pct": "1%-3%", "children": []},
        ]
    }
    exported = admin_client.post(
        "/diseases/atlas/export",
        json={"disease_name": "图谱测试", "title": "测试分型", "tree": tree},
    )
    assert exported.status_code == 200, exported.text
    workbook = load_workbook(BytesIO(exported.content))
    sheet = workbook["图谱"]
    assert [sheet.cell(1, col).value for col in (2, 3, 4)] == [0, 1, 2]
    pct_col = 2 + 3
    assert sheet.cell(1, pct_col).value == "占比"
    assert sheet.cell(1, pct_col + 1).value == "说明"
    assert sheet.cell(2, 2).value == "上皮性肿瘤"
    assert sheet.cell(2, pct_col).value == "90%"
    assert sheet.cell(4, 4).value == "高级别浆液性癌"
    assert sheet.cell(4, pct_col).value == "70%-80%"

    imported = admin_client.post(
        "/diseases/atlas/import",
        content=exported.content,
        headers={"Content-Type": "application/octet-stream"},
    )
    assert imported.status_code == 200, imported.text
    got = imported.json()["tree"]
    assert got["branches"][0]["label"] == "上皮性肿瘤"
    assert got["branches"][0]["pct"] == "90%"
    assert got["branches"][0]["detail"] == "按细胞类型分类"
    assert got["branches"][0]["children"][0]["label"] == "浆液性肿瘤"
    assert got["branches"][0]["children"][0]["children"][0]["pct"] == "70%-80%"
    assert got["branches"][1]["label"] == "癌肉瘤"

    name = f"{PREFIX}图谱保存测试"
    created = admin_client.post("/diseases", json={"疾病名称": name})
    assert created.status_code == 200, created.text
    disease_id = created.json()["疾病ID"]
    manual = json.loads(json.dumps(tree, ensure_ascii=False))
    manual["branches"][0]["label"] = "上皮性肿瘤（人工）"
    manual["branches"][0]["children"][0]["children"][0]["pct"] = "75%"
    saved = admin_client.post(
        f"/diseases/{disease_id}/atlas",
        json={
            "variant_key": "v0_testkey",
            "title": "测试分型",
            "sources": ["S9"],
            "auto": tree,
            "manual": manual,
            "filename": "edited.xlsx",
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_manual"] is True
    record = admin_client.get(f"/diseases/{disease_id}").json()["display_snapshot"]["atlas_records"]["v0_testkey"]
    assert record["auto"]["branches"][0]["label"] == "上皮性肿瘤"
    assert record["auto"]["branches"][0]["children"][0]["children"][0]["pct"] == "70%-80%"
    assert record["manual"]["branches"][0]["label"] == "上皮性肿瘤（人工）"
    assert record["manual"]["branches"][0]["children"][0]["children"][0]["pct"] == "75%"
    assert record["manual"]["filename"] == "edited.xlsx"
    assert record["manual"]["updated_by"] == ADMIN

    auto_only = admin_client.post(
        f"/diseases/{disease_id}/atlas",
        json={"variant_key": "v0_testkey", "auto": tree},
    )
    assert auto_only.status_code == 200, auto_only.text
    record = admin_client.get(f"/diseases/{disease_id}").json()["display_snapshot"]["atlas_records"]["v0_testkey"]
    assert record["manual"]["branches"][0]["label"] == "上皮性肿瘤（人工）"

    restored = admin_client.post(
        f"/diseases/{disease_id}/atlas",
        json={"variant_key": "v0_testkey", "manual": None},
    )
    assert restored.status_code == 200, restored.text
    record = admin_client.get(f"/diseases/{disease_id}").json()["display_snapshot"]["atlas_records"]["v0_testkey"]
    assert "manual" not in record
    assert record["auto"]["branches"][0]["label"] == "上皮性肿瘤"

    bad_file = admin_client.post(
        "/diseases/atlas/import",
        content=b"not-an-xlsx",
        headers={"Content-Type": "application/octet-stream"},
    )
    assert bad_file.status_code == 400
    bad_tree = admin_client.post("/diseases/atlas/export", json={"tree": {"branches": []}})
    assert bad_tree.status_code == 400


def test_generate_atlas_endpoint_and_keep_generator_metadata(admin_client, monkeypatch):
    import disease_routes

    called = {}

    def fake_generate(disease_name, mode, variant_title, primary_sources, proportion_sources, draft_text, sources):
        called.update(
            {
                "disease_name": disease_name,
                "mode": mode,
                "variant_title": variant_title,
                "primary_sources": primary_sources,
                "proportion_sources": proportion_sources,
                "draft_text": draft_text,
                "sources": sources,
            }
        )
        return {
            "ok": True,
            "tree": {
                "branches": [{"label": "经典型霍奇金淋巴瘤", "pct": "", "detail": "", "children": []}],
                "rootDetail": "按原始资料生成",
                "notes": [],
                "generator": "think",
                "atlas_version": 5,
                "model": "qwen3.8-flash",
                "generated_at": "2026-12-29T12:00:00",
                "source_ids": ["S1"],
            },
            "model": "qwen3.8-flash",
            "warnings": [],
        }

    monkeypatch.setattr(disease_routes, "generate_disease_atlas", fake_generate)
    response = admin_client.post(
        "/diseases/atlas/generate",
        json={
            "disease_name": "淋巴瘤",
            "mode": "overview",
            "variant_title": "总览分型",
            "primary_sources": ["S1"],
            "proportion_sources": ["S2"],
            "draft_text": "草稿",
            "sources": [{"id": "S1", "title": "来源", "url": "https://example.com", "kind": "web_search"}],
        },
    )
    assert response.status_code == 200, response.text
    assert called["disease_name"] == "淋巴瘤"
    assert called["mode"] == "overview"
    assert called["primary_sources"] == ["S1"]
    assert called["proportion_sources"] == ["S2"]
    assert response.json()["tree"]["generator"] == "think"

    created = admin_client.post("/diseases", json={"疾病名称": f"{PREFIX}图谱接口测试"})
    disease_id = created.json()["疾病ID"]
    saved = admin_client.post(
        f"/diseases/{disease_id}/atlas",
        json={
            "variant_key": "v1_thinktest",
            "title": "总览分型",
            "sources": ["S1"],
            "auto": response.json()["tree"],
        },
    )
    assert saved.status_code == 200, saved.text
    record = admin_client.get(f"/diseases/{disease_id}").json()["display_snapshot"]["atlas_records"]["v1_thinktest"]
    assert record["auto"]["generator"] == "think"
    assert record["auto"]["atlas_version"] == 5
    assert record["auto"]["model"] == "qwen3.8-flash"
    assert record["auto"]["source_ids"] == ["S1"]
    assert "manual" not in record
