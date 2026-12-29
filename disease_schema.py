"""疾病信息的最终表头、字段映射和数据清洗。

数据库列名与接口返回键均使用业务提供的中文表头；代码内部使用英文属性名。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from models import Disease

# 药品/疾病最终表头（顺序即导出列顺序）
HEADERS = [
    "疾病ID",
    "疾病编码",
    "疾病名称",
    "疾病别名",
    "英文缩写",
    "疾病大类",
    "疾病简介",
    "药品申报信息中提及疾病信息1",
    "药品申报信息中提及疾病信息2",
    "药品申报信息中提及疾病信息3",
    "疾病分期",
    "疾病分型",
    "分型占比",
    "疾病症状",
    "主要接诊科室",
    "常见合并症",
    "疾病确诊方式",
    "确诊所需设备/检查",
    "患者就诊旅程",
    "优先就诊医院类型",
    "是否存在特定机构开展",
    "特定机构说明/备注",
    "高发人群/年龄",
    "高发地区/省份",
    "高发季节",
    "主要治疗方式",
    "治疗方案",
    "治疗药品名称",
    "治疗手术名称",
    "治疗周期",
    "就诊频率",
    "预防/随访",
    "患病率",
    "年发病率",
    "全国发病人数",
    "全国患病人数",
    "全国手术量",
    "全国住院人数",
    "全国就诊率",
    "诊断率",
    "预估全国年就诊患者量",
    "患者量",
    "统计年份",
    "统计口径",
    "审核状态",
    "更新时间",
    "备注",
]

# 流行病学与统计：界面单独按表格展示（每行一个年份/口径）。
EPIDEMIOLOGY_HEADERS = [
    "患病率",
    "年发病率",
    "全国发病人数",
    "全国患病人数",
    "全国手术量",
    "全国住院人数",
    "全国就诊率",
    "诊断率",
    "预估全国年就诊患者量",
    "患者量",
    "统计年份",
    "统计口径",
]

FIELD_ATTRS = {
    "疾病ID": "disease_id",
    "疾病编码": "disease_code",
    "疾病名称": "disease_name",
    "疾病别名": "aliases",
    "英文缩写": "abbreviation",
    "疾病大类": "category",
    "疾病简介": "summary",
    "药品申报信息中提及疾病信息1": "drug_pdf_disease_info_1",
    "药品申报信息中提及疾病信息2": "drug_pdf_disease_info_2",
    "药品申报信息中提及疾病信息3": "drug_pdf_disease_info_3",
    "疾病分期": "stages",
    "疾病分型": "subtypes",
    "分型占比": "subtype_proportions",
    "疾病症状": "symptoms",
    "主要接诊科室": "departments",
    "常见合并症": "comorbidities",
    "疾病确诊方式": "diagnosis",
    "确诊所需设备/检查": "diagnostic_equipment",
    "患者就诊旅程": "patient_journey",
    "优先就诊医院类型": "preferred_hospital_types",
    "是否存在特定机构开展": "has_special_institution",
    "特定机构说明/备注": "special_institution_note",
    "高发人群/年龄": "high_risk_population",
    "高发地区/省份": "high_risk_regions",
    "高发季节": "high_risk_seasons",
    "主要治疗方式": "treatment_methods",
    "治疗方案": "treatment_plan",
    "治疗药品名称": "treatment_drugs",
    "治疗手术名称": "treatment_surgeries",
    "治疗周期": "treatment_duration",
    "就诊频率": "visit_frequency",
    "预防/随访": "prevention_followup",
    "患病率": "prevalence",
    "年发病率": "annual_incidence",
    "统计年份": "stat_year",
    "统计口径": "stat_scope",
    "全国发病人数": "national_cases",
    "全国患病人数": "national_patients",
    "全国手术量": "national_surgeries",
    "全国住院人数": "national_hospitalizations",
    "全国就诊率": "national_visit_rate",
    "诊断率": "diagnosis_rate",
    "预估全国年就诊患者量": "estimated_annual_visit_patients",
    "患者量": "patient_volume_unit",
    "审核状态": "review_status",
    "更新时间": "updated_time",
    "备注": "note",
}

ATTR_TO_HEADER = {attr: header for header, attr in FIELD_ATTRS.items()}

# 允许导入/写入时使用的别名（兼容旧写法或英文属性名）
HEADER_ALIASES = {
    "英文缩写（不要写英文全称）": "英文缩写",
    "英文缩写(不要写英文全称)": "英文缩写",
    "统计口径/地区": "统计口径",
    "患者量单位（人/万）": "患者量",
    "患者量单位": "患者量",
}

MULTI_VALUE_HEADERS = {
    "疾病别名",
    "疾病分期",
    "疾病分型",
    "疾病症状",
    "主要接诊科室",
    "常见合并症",
    "高发人群/年龄",
    "高发地区/省份",
    "高发季节",
    "主要治疗方式",
    "治疗药品名称",
    "治疗手术名称",
    "确诊所需设备/检查",
    "优先就诊医院类型",
}

NUMERIC_HEADERS = {
    "全国发病人数",
    "全国患病人数",
    "全国手术量",
    "全国住院人数",
    "预估全国年就诊患者量",
}

# 数值类字段的单位写在数字后面，不放在表头里。
NUMERIC_UNITS = {
    "全国发病人数": "人",
    "全国患病人数": "人",
    "全国手术量": "台",
    "全国住院人数": "人",
    "预估全国年就诊患者量": "人",
}

FLAG_HEADER = "是否存在特定机构开展"

_CTRL_RE = re.compile(r"[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]")
_MULTI_SEP_RE = re.compile(r"[;；,，、\r\n]+")
_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def canonical_header(key: str) -> str | None:
    """把入参键名转成最终表头；支持中文表头、别名字段和英文属性名。"""
    text = str(key or "").strip()
    if not text:
        return None
    text = HEADER_ALIASES.get(text, text)
    if text in FIELD_ATTRS:
        return text
    if text in ATTR_TO_HEADER:
        return ATTR_TO_HEADER[text]
    return None


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, bool):
        return "是" if value else "否"
    return _CTRL_RE.sub("", str(value)).strip()


def _normalize_multi(value: str) -> str:
    parts = []
    for part in _MULTI_SEP_RE.split(value):
        part = part.strip()
        if part and part not in parts:
            parts.append(part)
    return "；".join(parts)


def _to_int(value: Any, header: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{header} 不是数字")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not value.is_integer():
            raise ValueError(f"{header} 需要是整数")
        return int(value)
    text = _clean_text(value).replace(",", "").replace("，", "").replace(" ", "")
    if text in {"", "-", "—", "N/A", "NA", "null", "None", "无", "暂无"}:
        return None
    multiplier = 1
    for unit in ("人次", "人", "台", "例", "次"):
        if text.endswith(unit):
            text = text[: -len(unit)]
            break
    if text.endswith("亿"):
        multiplier = 100_000_000
        text = text[:-1]
    elif text.endswith("万"):
        multiplier = 10_000
        text = text[:-1]
    if not _NUMBER_RE.fullmatch(text):
        raise ValueError(f"{header} 不是可识别的数字：{value}")
    number = float(text) * multiplier
    if not number.is_integer():
        raise ValueError(f"{header} 换算后不是整数：{value}")
    return int(number)


def _to_flag(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int):
        if value in (0, 1):
            return value
        raise ValueError(f"{FLAG_HEADER} 只能是 0/1/空")
    text = _clean_text(value).lower()
    if text in {"", "未知", "不详", "不确定", "null", "none", "n/a", "na"}:
        return None
    if text in {"1", "true", "yes", "y", "是", "有", "开展"}:
        return 1
    if text in {"0", "false", "no", "n", "否", "无", "未开展"}:
        return 0
    raise ValueError(f"{FLAG_HEADER} 只能填是/否、1/0 或留空")


def clean_payload(payload: dict, *, allow_id: bool = True) -> dict:
    """把中文表头/英文属性混用的入参清洗成 Disease 属性字典。"""
    values: dict[str, Any] = {}
    for raw_key, raw_value in (payload or {}).items():
        header = canonical_header(raw_key)
        if not header:
            continue
        attr = FIELD_ATTRS[header]
        if attr in {"updated_time", "created_at", "created_by", "updated_by"}:
            continue
        if attr == "disease_id":
            if not allow_id:
                continue
            text = _clean_text(raw_value)
            if not text:
                continue
            if len(text) > 64:
                raise ValueError("疾病ID 长度不能超过 64")
            if "/" in text or any(char.isspace() for char in text):
                raise ValueError("疾病ID 不能包含空白或斜杠")
            values[attr] = text
            continue
        if attr == "disease_code":
            text = _clean_text(raw_value)
            if len(text) > 100:
                raise ValueError("疾病编码长度不能超过 100")
            values[attr] = text or None
            continue
        if header in NUMERIC_HEADERS:
            values[attr] = _to_int(raw_value, header)
            continue
        if header == FLAG_HEADER:
            values[attr] = _to_flag(raw_value)
            continue
        text = _clean_text(raw_value)
        if header in MULTI_VALUE_HEADERS:
            text = _normalize_multi(text)
        # 业务表头可能与物理数据库列名不同（历史列名保留，业务表头已改名）
        column = getattr(Disease, attr).property.columns[0]
        length = getattr(column.type, "length", None)
        if length and len(text) > int(length):
            raise ValueError(f"{header} 长度不能超过 {length}")
        values[attr] = text
    return values


def _trim_number(value: float) -> str:
    text = f"{value:.4f}".rstrip("0").rstrip(".")
    return text or "0"


def format_count_value(value, unit: str = "人") -> str:
    """把人数/台数格式化成“数字+单位”的展示值，例如 117600 → 11.76万人。"""
    if value is None or value == "":
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(number - round(number)) < 1e-6:
        integer = int(round(number))
        if integer >= 100_000_000:
            return f"{_trim_number(integer / 100_000_000)}亿{unit}"
        if integer >= 10_000:
            return f"{_trim_number(integer / 10_000)}万{unit}"
        return f"{integer}{unit}"
    return f"{_trim_number(number)}{unit}"


def to_dict(row: Disease) -> dict:
    """按最终表头顺序返回全部业务字段；人数类数值带单位后缀。"""
    result = {}
    for header in HEADERS:
        attr = FIELD_ATTRS[header]
        value = getattr(row, attr)
        if isinstance(value, datetime):
            value = value.strftime("%Y-%m-%d %H:%M:%S")
        elif header == FLAG_HEADER:
            if value is None or str(value).strip() == "":
                value = ""
            elif value in (1, True) or str(value).strip().lower() in {"1", "true", "是", "有", "开展"}:
                value = "是"
            elif value in (0, False) or str(value).strip().lower() in {"0", "false", "否", "无", "未开展"}:
                value = "否"
        elif value is None and header not in NUMERIC_HEADERS and header != FLAG_HEADER:
            value = ""
        if value is not None and header in NUMERIC_HEADERS:
            value = format_count_value(value, NUMERIC_UNITS[header])
        result[header] = value
    return result


def next_disease_id(db) -> str:
    """生成 D0001 形式的疾病ID。"""
    max_number = 0
    for (value,) in db.query(Disease.disease_id).all():
        match = re.fullmatch(r"D(\d+)", str(value or ""))
        if match:
            max_number = max(max_number, int(match.group(1)))
    return f"D{max_number + 1:04d}"


def export_row(row: Disease) -> list:
    data = to_dict(row)
    return ["" if data[header] is None else data[header] for header in HEADERS]
