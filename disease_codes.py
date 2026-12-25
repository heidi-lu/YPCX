# -*- coding: utf-8 -*-
"""疾病编码匹配（本地字典，不调用 LLM）。

字典：用户 2026-12-24 提供的 `疾病编码.csv`（国家医保局疾病诊断编码，医保版 ICD-10 2.0 口径）。
- 只按官方目录做精确 / 同义 / 规则派生匹配，匹配不到就返回 None，不猜编码；
- 返回命中的主要编码、标准疾病名称、匹配方式和候选（有歧义时显式标出）。
"""
from __future__ import annotations

import csv
import logging
import re
import unicodedata
from collections import defaultdict, deque
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from disease_sources import DISEASE_CODE_SOURCE

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
CODE_FILE = BASE_DIR / DISEASE_CODE_SOURCE["file"]
CODE_FILE_ENCODING = DISEASE_CODE_SOURCE["encoding"]
CODE_SOURCE_NAME = DISEASE_CODE_SOURCE["name"]
CODE_SOURCE_URL = DISEASE_CODE_SOURCE["url"]

try:
    from disease_terms import ALIASES_DICT, DISEASE_ALIASES
except Exception:  # pragma: no cover - 字典缺失时仍可精确匹配
    logger.warning("医学别名表加载失败，疾病编码匹配只做目录内匹配")
    ALIASES_DICT, DISEASE_ALIASES = {}, {}

_TRAILING_PUNCT = "。.;；,，、 "
_PARENS_RE = re.compile(r"[（(][^）)]*[）)]")
_TRAILING_WORDS = ("病", "症")
_MIN_MATCH_SCORE = 18
# 这些词太泛，不能作为“去掉前缀后的后缀病名”去兜底匹配（例如 脑出血 不能匹配成 出血 R58）
_GENERIC_SUFFIX_STOP = {
    "出血", "感染", "贫血", "发热", "疼痛", "水肿", "休克", "昏迷", "结石", "积液",
    "梗死", "缺血", "溃疡", "梗阻", "血栓", "栓塞", "穿孔", "痉挛", "炎症", "中毒",
    "骨折", "损伤", "过敏", "乏力", "头晕", "呕吐", "腹泻", "咳嗽", "咯血", "血尿",
    "蛋白尿", "黄疸", "腹水", "皮疹", "瘙痒", "失眠", "焦虑", "恶性肿瘤", "肿瘤",
    "癌", "囊肿", "息肉", "增生", "坏死", "衰竭", "功能不全", "功能减退", "功能亢进",
    "综合征",
}


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    text = text.replace("其它", "其他")
    text = re.sub(r"\s+", "", text)
    return text.strip(_TRAILING_PUNCT)


@dataclass(frozen=True)
class CodeEntry:
    code: str
    name: str
    sub_code: str
    sub_name: str
    category_code: str
    category_name: str
    extra_code: str
    classification: str
    classification_name: str

    def brief(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "sub_code": self.sub_code,
            "sub_name": self.sub_name,
            "category_code": self.category_code,
            "category_name": self.category_name,
        }


@dataclass(frozen=True)
class CodeCatalog:
    entries: tuple[CodeEntry, ...]
    by_name: dict[str, list[CodeEntry]]
    alias_norm: dict[str, str]

    def __len__(self) -> int:
        return len(self.entries)


def _build_alias_map() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for raw_key, canonical in ALIASES_DICT.items():
        norm = _normalize(raw_key)
        if norm:
            mapping.setdefault(norm, canonical)
        lowered = str(raw_key or "").strip().lower()
        if lowered:
            mapping.setdefault(lowered, canonical)
    return mapping


@lru_cache(maxsize=1)
def load_code_catalog() -> CodeCatalog:
    """读取并按标准疾病名称建立索引（进程内缓存）。"""
    if not CODE_FILE.exists():
        raise FileNotFoundError(f"疾病编码字典不存在：{CODE_FILE}")
    entries: list[CodeEntry] = []
    by_name: dict[str, list[CodeEntry]] = defaultdict(list)
    with CODE_FILE.open("r", encoding=CODE_FILE_ENCODING, newline="") as handle:
        for row in csv.DictReader(handle):
            code = str(row.get("主要编码") or "").strip()
            name = str(row.get("疾病名称") or "").strip()
            if not code or not name:
                continue
            entry = CodeEntry(
                code=code,
                name=name,
                sub_code=str(row.get("亚目") or "").strip(),
                sub_name=str(row.get("亚目名称") or "").strip(),
                category_code=str(row.get("类目") or "").strip(),
                category_name=str(row.get("类目名称") or "").strip(),
                extra_code=str(row.get("附加编码") or "").strip(),
                classification=str(row.get("分类") or "").strip(),
                classification_name=str(row.get("分类名称") or "").strip(),
            )
            norm = _normalize(name)
            if not norm:
                continue
            entries.append(entry)
            by_name[norm].append(entry)
    logger.info("疾病编码字典加载完成：%s 条主要编码", len(entries))
    return CodeCatalog(entries=tuple(entries), by_name=dict(by_name), alias_norm=_build_alias_map())


# ---------------------------------------------------------------------------
# 变体生成
# ---------------------------------------------------------------------------

def _push(queue: deque, variants: dict, value: str, penalty: int, kind: str) -> None:
    value = _normalize(value)
    if len(value) < 2 or penalty > 12:
        return
    previous = variants.get(value)
    if previous is None or previous[0] > penalty:
        variants[value] = (penalty, kind)
        queue.append((value, penalty, kind))


def _generate_variants(term: str) -> dict[str, tuple[int, str]]:
    """生成同一病名的匹配变体，返回 {规范化文本: (代价, 方式)}。"""
    base = _normalize(term)
    variants: dict[str, tuple[int, str]] = {}
    if len(base) < 2:
        return variants
    queue: deque = deque([(base, 0, "exact")])
    variants[base] = (0, "exact")
    while queue:
        value, penalty, kind = queue.popleft()
        if penalty >= 9:
            continue

        without_parens = _normalize(_PARENS_RE.sub("", value))
        if without_parens and without_parens != value:
            _push(queue, variants, without_parens, penalty + 1, "去掉括注")

        for prefix in ("原发性", "继发性"):
            if value.startswith(prefix) and len(value) > len(prefix) + 1:
                _push(queue, variants, value[len(prefix):], penalty + 3, "去除前缀")

        if "癌" in value:
            _push(queue, variants, value.replace("癌", "恶性肿瘤"), penalty + 4, "癌→恶性肿瘤")
        if "乳腺" in value:
            _push(queue, variants, value.replace("乳腺", "乳房"), penalty + 2, "乳腺→乳房")
        if value.endswith(_TRAILING_WORDS) and len(value) > 3:
            _push(queue, variants, value[:-1], penalty + 4, "去掉病/症后缀")
    return variants


def _candidate_from_entry(
    entry: CodeEntry, *, score: int, matched_term: str, matched_variant: str,
    matched_field: str, match_type: str,
) -> dict:
    return {
        "code": entry.code,
        "name": entry.name,
        "sub_code": entry.sub_code,
        "sub_name": entry.sub_name,
        "category_code": entry.category_code,
        "category_name": entry.category_name,
        "matched_term": matched_term,
        "matched_variant": matched_variant,
        "matched_field": matched_field,
        "match_type": match_type,
        "score": score,
    }


def _match_term(catalog: CodeCatalog, term: str, priority: int, field_label: str) -> list[dict]:
    candidates: list[dict] = []
    variants = _generate_variants(term)
    for variant, (penalty, kind) in variants.items():
        entries = catalog.by_name.get(variant)
        if entries:
            for entry in entries:
                candidates.append(_candidate_from_entry(
                    entry,
                    score=priority - penalty,
                    matched_term=term,
                    matched_variant=variant,
                    matched_field=field_label,
                    match_type=kind,
                ))
            continue
        # 没有命中时，尝试用病名的后缀去匹配目录（例如 过敏性哮喘 → 哮喘）
        if len(variant) > 2:
            for start in range(1, len(variant) - 1):
                suffix = variant[start:]
                if len(suffix) < 2:
                    continue
                if suffix in _GENERIC_SUFFIX_STOP:
                    continue
                entries = catalog.by_name.get(suffix)
                if entries:
                    for entry in entries:
                        candidates.append(_candidate_from_entry(
                            entry,
                            score=priority - penalty - 12,
                            matched_term=term,
                            matched_variant=suffix,
                            matched_field=field_label,
                            match_type="后缀匹配",
                        ))
                    break
    return candidates


def _alias_expansions(catalog: CodeCatalog, term: str) -> list[tuple[str, int]]:
    """通过项目内医学别名词典找规范名和同义词，返回 [(候选词, 额外代价)]。"""
    raw = str(term or "").strip()
    if not raw:
        return []
    canonical = catalog.alias_norm.get(_normalize(raw)) or catalog.alias_norm.get(raw.lower())
    if not canonical:
        return []
    expanded: list[tuple[str, int]] = [(canonical, 6)]
    for index, alias in enumerate(DISEASE_ALIASES.get(canonical, [])):
        alias = str(alias or "").strip()
        if alias and _normalize(alias) != _normalize(raw):
            # 词典里排在前面的别名优先；英文/不存在的别名只会降低一点优先级
            expanded.append((alias, 10 + min(index, 6)))
    return expanded


def match_disease_code(
    name: str,
    *,
    canonical_name: str = "",
    aliases: list[str] | tuple[str, ...] = (),
    abbreviations: list[str] | tuple[str, ...] = (),
) -> dict | None:
    """把疾病名匹配到医保疾病编码字典，返回主编码和命中依据；匹配不到返回 None。"""
    try:
        catalog = load_code_catalog()
    except Exception as exc:  # noqa: BLE001 - 编码字典读取失败不能阻塞疾病检索
        logger.warning("疾病编码字典读取失败: %s", exc)
        return None

    # 优先级：用户输入 > 结果里的病名 > 英文缩写 > 疾病别名（别名只在前面都没中时兜底）
    primary_terms: list[tuple[str, int, str]] = []
    seen: set[tuple[str, str]] = set()

    def add_primary(text: str, priority: int, label: str) -> None:
        cleaned = str(text or "").strip()
        if not cleaned or len(cleaned) > 80:
            return
        key = (label, _normalize(cleaned))
        if key in seen:
            return
        seen.add(key)
        primary_terms.append((cleaned, priority, label))

    add_primary(name, 42, "用户输入")
    add_primary(canonical_name, 40, "结果疾病名称")
    for abbr in abbreviations or ():
        add_primary(abbr, 30, "英文缩写")
    for alias in aliases or ():
        add_primary(alias, 26, "疾病别名")

    candidates: list[dict] = []
    for text, priority, label in primary_terms:
        candidates.extend(_match_term(catalog, text, priority, label))
        for expanded, penalty in _alias_expansions(catalog, text):
            if priority - penalty < 8:
                continue
            candidates.extend(_match_term(catalog, expanded, priority - penalty, f"{label}·同义"))

    if not candidates:
        return None

    # 同一编码可能有多个命中来源：保留得分最高的那条
    best_by_code: dict[str, dict] = {}
    for item in candidates:
        if item["score"] < _MIN_MATCH_SCORE:
            continue
        code = item["code"]
        current = best_by_code.get(code)
        if current is None or (item["score"], item["matched_term"]) > (current["score"], current["matched_term"]):
            best_by_code[code] = item
    if not best_by_code:
        return None
    reference = _normalize(primary_terms[0][0]) if primary_terms else ""
    similarities: dict[str, float] = {}
    for code, item in best_by_code.items():
        similarities[code] = SequenceMatcher(None, reference, _normalize(item["name"])).ratio()
    ordered = sorted(
        best_by_code.values(),
        key=lambda item: (-item["score"], -similarities[item["code"]], len(item["code"]), item["code"]),
    )
    top = ordered[0]
    top_score = top["score"]
    tied = [item for item in ordered if item["score"] == top_score]
    ambiguous = len(tied) > 1

    return {
        "code": top["code"],
        "name": top["name"],
        "sub_code": top["sub_code"],
        "sub_name": top["sub_name"],
        "category_code": top["category_code"],
        "category_name": top["category_name"],
        "matched_term": top["matched_term"],
        "matched_variant": top["matched_variant"],
        "matched_field": top["matched_field"],
        "match_type": top["match_type"],
        "ambiguous": ambiguous,
        "candidates": [item["code"] + " " + item["name"] for item in (tied if ambiguous else [top])[:5]],
        "source": CODE_SOURCE_NAME,
        "source_url": CODE_SOURCE_URL,
    }
