"""从国家医保局年度目录 Excel（多 sheet）生成 nhi_dictionary.json。

数据源：``data/2026_import/20xx年国家医保药品目录*.xlsx``
（2000、2004、2009、2017、2019–2026 共 12 版）

设计要点
--------
1. 键 = ``通用名|剂型``（NFKC、全角括号→半角、去空白）。
2. 时间轴按 **全国施行年**（下称「执行年」）存：目录版本年不等于进医保时间，
   例如 2019 版目录 2020-01-01 起施行，2026 版 2027-01-01 起施行。
3. ``restriction_timeline`` 逐年保存 **当年限制原文全文**，不压缩、不去重，
   供前端按年匹配「某适应症哪一年进医保」。
4. 跨年改名用 ``药品归一映射表.csv`` 合并成同一个键，旧名写进 ``aliases``；
   只在同一剂型内合并（不跨剂型）。
5. 目录里没有剂型列的部分（中成药、协议期内谈判药品、竞价药品、商保）先用
   映射表补，再按药名推断，都没有才留空。
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import unicodedata
from collections import Counter, defaultdict

from openpyxl import load_workbook

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CATALOG_DIR = os.path.join(BASE_DIR, "data", "2026_import")
DEFAULT_MAP_CSV = os.path.join(DEFAULT_CATALOG_DIR, "药品归一映射表.csv")
NAME_MAP_PATH = os.path.join(BASE_DIR, "data", "nhi_normalization", "nhi_name_map.json")
DEFAULT_OUTPUT = os.path.join(BASE_DIR, "nhi_dictionary.json")

# 目录版本年 -> (执行年, 执行日期, 版本年)；2017 版当年内施行，无全国统一施行日
EDITION_MAP = {
    2000: ("2000", "2000年5月25日", "2000"),
    2004: ("2004", "2004年", "2004"),
    2009: ("2009", "2009年12月", "2009"),
    2017: ("2017", "2017年", "2017"),
    2019: ("2020", "2020年1月1日", "2019"),
    2020: ("2021", "2021年3月1日", "2020"),
    2021: ("2022", "2022年1月1日", "2021"),
    2022: ("2023", "2023年3月1日", "2022"),
    2023: ("2024", "2024年1月1日", "2023"),
    2024: ("2025", "2025年1月1日", "2024"),
    2025: ("2026", "2026年1月1日", "2025"),
    2026: ("2027", "2027年1月1日", "2026"),
}

# sheet 名前缀 -> 目录类型；前缀匹配，因为逐年写法不同（"西药部分" / "西药"）
SHEET_KINDS = (
    ("商业健康保险创新药品", "商业健康保险创新药"),
    ("协议期内谈判药品", "基本医保"),
    ("竞价药品", "基本医保"),
    ("西药", "基本医保"),
    ("中成药", "基本医保"),
    ("中药部分", "基本医保"),
)

COLUMN_ALIASES = {
    "name": ("药品名称", "中文名称", "名称"),
    "dosage_form": ("剂型",),
    "code": ("编号",),
    "drug_class": ("药品分类",),
    "part": ("部分",),
    "restriction": ("备注", "适应症", "限制使用范围"),
    "price": ("医保支付标准",),
    "brand_name": ("商品名",),
    "holder": ("上市许可持有人",),
    "licensee": ("被授权企业",),
    "validity": ("协议有效期", "支付标准有效期", "有效期"),
    "exec_time": ("执行时间", "执行日期"),
    "year_direct": ("年份",),
}

_ALL_CLASSES = frozenset({"甲", "乙", "丙"})

# 剂型推断：只在目录/映射表都没给剂型时用，顺序敏感（"注射用X片" 先判注射剂）
_FORM_RULES = (
    (("注射用", "注射液", "注射剂", "冻干粉针", "粉针"), "注射剂"),
    (("滴眼液", "滴眼剂", "眼用凝胶"), "滴眼剂"),
    (("口服液", "口服溶液", "口服混悬液", "混悬液", "糖浆", "滴剂"), "口服液体剂"),
    (("颗粒",), "颗粒剂"),
    (("胶囊",), "胶囊剂"),
    (("软膏", "乳膏", "凝胶", "糊剂"), "软膏剂"),
    (("气雾剂", "喷雾剂", "吸入粉雾"), "吸入剂"),
    (("植入",), "植入剂"),
    (("栓",), "栓剂"),
    (("丸",), "丸剂"),
    (("散",), "散剂"),
    (("片",), "片剂"),
)

# 药名末尾括号里如果是这些词，说明那是剂型清单（凡例：中成药剂型不单列，写在药名括号里）
_FORM_SUFFIXES = (
    "口服溶液剂", "口服混悬剂", "干混悬剂", "口服液体剂", "注射剂", "注射液", "滴眼剂", "滴鼻剂",
    "滴耳剂", "喷雾剂", "气雾剂", "凝胶剂", "洗剂", "搽剂", "栓剂", "散剂", "丸剂", "片剂",
    "胶囊剂", "颗粒剂", "糖浆剂", "合剂", "胶剂", "膏剂", "贴剂", "膜剂", "涂剂", "糊剂",
    "泡腾片", "泡腾颗粒", "咀嚼片", "分散片", "肠溶片", "肠溶胶囊", "缓释片", "缓释胶囊",
    "软胶囊", "硬胶囊", "胶丸", "滴丸", "口服液", "颗粒", "胶囊", "片", "丸", "散", "膏",
    "栓", "贴", "酊", "露", "茶", "酒", "锭", "丹", "曲", "饮",
)
_TRAILING_PAREN_RE = re.compile(r"[（(]([^）)]*)[）)]\s*$")
_FORM_SPLIT_RE = re.compile(r"[、，,;；/]")
_FORM_TOKEN_RE = re.compile(r"(?:" + "|".join(sorted(_FORM_SUFFIXES, key=len, reverse=True)) + r")$")
_NAME_HAS_CODE_RE = re.compile(r"[0-9A-Za-zⅠⅡⅢⅣⅤⅥ]")


# ============ 文本归一 ============
def normalize_text_key(text: str) -> str:
    """NFKC + 去空白 + 统一括号；只用于 key，不改展示名。"""
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = value.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", value)


def normalize_compound_key(name: str, form: str) -> str:
    return f"{normalize_text_key(name)}|{normalize_text_key(form)}"


def normalize_key_string(key: str) -> str:
    name, _sep, form = str(key or "").partition("|")
    return normalize_compound_key(name, form)


def _clean_text(raw) -> str:
    """去换行/多余空白，保留中文标点。xlsx 单元格常把一句话折成两行。"""
    text = str(raw or "").replace("\u00a0", " ")
    return re.sub(r"\s+", "", text)


_EMPTY_MARKS = frozenset({"无", "-", "—", "/", "／", "无。", "不适用"})


def _clean_field(raw) -> str:
    """「无 / - / —」这类占位值统一当空，避免把「无」写进商品名、支付标准。"""
    text = _clean_text(raw)
    return "" if text in _EMPTY_MARKS else text


# ============ 日期 ============
def normalize_execution_date(raw: str) -> str:
    """把 2023年3月1日 / 2023-03-01 / 2017年 规范成可展示的中文日期。"""
    text = re.sub(r"\s+", "", str(raw or ""))
    m = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})?日?", text)
    if m:
        year, month, day = m.group(1), int(m.group(2)), m.group(3)
        return f"{year}年{month}月" + (f"{int(day)}日" if day else "")
    m = re.search(r"(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if m:
        return f"{m.group(1)}年{int(m.group(2))}月{int(m.group(3))}日"
    m = re.search(r"(20\d{2})", text)
    return f"{m.group(1)}年" if m else ""


def get_val(row, idx):
    if 0 <= idx < len(row):
        v = row[idx]
        return v.strip() if isinstance(v, str) else ("" if v is None else str(v).strip())
    return ""


def parse_execution(row, col_idx):
    """返回 (执行年份, 执行日期, 来源)。执行时间优先，不以文件名/年份列为准。"""
    exec_time = get_val(row, col_idx.get("exec_time", -1))
    exec_date = normalize_execution_date(exec_time)
    if exec_date:
        year = exec_date[:4]
        return year, exec_date, "执行时间"
    year = get_val(row, col_idx.get("year_direct", -1))
    if re.fullmatch(r"\d{4}", year) and 1900 <= int(year) <= 2099:
        return year, f"{year}年", "年份列"
    return "", "", ""


# ============ 目录读取 ============
def sheet_catalog_type(title: str) -> str:
    """sheet 名 -> 目录类型；不属于医保目录数据的 sheet（凡例、名单等）返回空。"""
    text = str(title or "").strip()
    for prefix, catalog_type in SHEET_KINDS:
        if text.startswith(prefix):
            return catalog_type
    return ""


def sheet_is_tcm(title: str) -> bool:
    """中成药的剂型不按凡例附表归并，只有西药才走「合并归类」。"""
    return str(title or "").strip().startswith(("中成药", "中药部分"))


def _split_forms(detail: str) -> list[str]:
    """把「普通片剂（片、素片…）、硬胶囊、软胶囊（胶丸）」拆成具体剂型清单。"""
    text = _clean_text(detail)
    out: list[str] = []
    for inner in re.findall(r"[（(]([^）)]*)[）)]", text):
        inner = re.sub(r"^含", "", inner)
        for piece in re.split(r"[、，,；;/]", inner):
            piece = piece.strip()
            if piece:
                out.append(piece)
    outer = re.sub(r"[（(][^）)]*[）)]", "", text)
    for piece in re.split(r"[、，,；;/]", outer):
        piece = piece.strip()
        if piece:
            out.append(piece)
    return out


def load_form_alias(catalog_dir: str) -> dict[str, str]:
    """从各年度凡例的「合并归类的剂型 / 包含的具体剂型」建 具体剂型 -> 归类剂型。

    西药剂型在《中国药典》「制剂通则」基础上合并归类（凡例·名称与剂型），
    所以 `片剂/硬胶囊/注射液/滴眼液` 这些具体写法要归到 `口服常释剂型/注射剂/滴眼剂`，
    否则同一药在 2017 与 2019 之后会因剂型写法不同而成两个键。
    """
    alias: dict[str, str] = {}
    for name in sorted(os.listdir(catalog_dir)):
        if name.startswith(("~$", ".")) or not name.lower().endswith((".xlsx", ".xlsm")):
            continue
        path = os.path.join(catalog_dir, name)
        try:
            wb = load_workbook(path, data_only=True, read_only=True)
        except Exception:  # noqa: BLE001
            continue
        try:
            for ws in wb.worksheets:
                if not any(token in str(ws.title) for token in ("凡例", "剂型归并")):
                    continue
                ws.reset_dimensions()  # 旧版整理文件的 dimension 记录为 1 列，需按内容重新探测
                rows = list(ws.iter_rows(values_only=True))
                header_at = None
                for i, row in enumerate(rows[:40]):
                    cells = [("" if v is None else str(v).strip()) for v in row]
                    if "包含的具体剂型" in cells:
                        header_at = (i, cells)
                        break
                if not header_at:
                    continue
                i, cells = header_at
                list_col = cells.index("包含的具体剂型")
                if "合并归类的剂型" in cells:
                    group_col = cells.index("合并归类的剂型")
                elif "剂型" in cells:
                    group_col = cells.index("剂型")
                else:
                    group_col = list_col - 1
                for row in rows[i + 1:]:
                    cells = [("" if v is None else str(v).strip()) for v in row]
                    if max(group_col, list_col) >= len(cells):
                        continue
                    group = cells[group_col]
                    detail = cells[list_col]
                    if not group or not detail or len(group) > 12 or not group.endswith(("剂型", "剂")):
                        continue
                    for form in _split_forms(detail) + [group]:
                        alias.setdefault(normalize_text_key(form), group)
        finally:
            wb.close()
    # 凡例表里只列了「硬胶囊/软胶囊/肠溶胶囊」，没单列「胶囊/胶囊剂」；
    # 目录里却有药名写「XX胶囊」、剂型列空着的情况，补两条兜底，否则会被拆成两个 key
    alias.setdefault("胶囊", "口服常释剂型")
    alias.setdefault("胶囊剂", "口服常释剂型")
    logger.info("凡例·合并归类的剂型载入 %d 条具体剂型", len(alias))
    return alias


def infer_dosage_form(name: str) -> str:
    core = normalize_text_key(name)
    for keys, form in _FORM_RULES:
        if any(k in core for k in keys):
            return form
    return ""


def is_form_list(content: str) -> bool:
    """括号里的内容是不是剂型清单（金莲花片（胶囊、颗粒、口服液、软胶囊））。"""
    items = [x.strip() for x in _FORM_SPLIT_RE.split(str(content or "")) if x.strip()]
    if not items:
        return False
    for item in items:
        if _NAME_HAS_CODE_RE.search(item) or len(item) > 6 or not _FORM_TOKEN_RE.search(item):
            return False
    return True


def _strip_form_word(text: str) -> str:
    """去掉末尾剂型词：消癌平丸 → 消癌平；云南白药 → 云南白药。"""
    value = _FORM_TOKEN_RE.sub("", text)
    return value or text


def _leading_forms(remainder: str) -> list[str]:
    """从「片」「颗粒(通关藤颗粒)」里取剂型：返回 [片] / [颗粒]。"""
    if not remainder:
        return []
    head = re.match(r"^([^（(]+)", remainder)
    word = (head.group(1) if head else remainder).strip()
    forms = [word] if word and _FORM_TOKEN_RE.fullmatch(word) else []
    paren = _TRAILING_PAREN_RE.search(remainder)
    if paren:
        for item in _FORM_SPLIT_RE.split(paren.group(1)):
            item = item.strip()
            # 括注里的名字（通关藤颗粒）不是剂型，长度超过 4 的不收
            if item and len(item) <= 4 and _FORM_TOKEN_RE.fullmatch(item):
                forms.append(item)
    return forms


def _split_outside_parens(text: str, seps: str = "、") -> list[str]:
    """按顿号切，但括号里的顿号不算（`脉络通片(胶囊、颗粒)` 要整段保留）。"""
    out: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in str(text or ""):
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        if ch in seps and depth == 0:
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    out.append("".join(buf))
    return [x.strip() for x in out if x.strip()]


def split_enumeration_name(name: str) -> tuple[str, list[str]] | None:
    """处理「主名、主名+剂型」的并写名（顿号分隔）。

    `云南白药、云南白药片(胶囊)` → 名字 `云南白药`，剂型 [`片`,`胶囊`]
    `消癌平丸、消癌平颗粒(通关藤颗粒)、消癌平片(通关藤片)` → 名字 `消癌平`，剂型 [`丸`,`颗粒`,`片`]

    用「各段的公共前缀」当主名（不是简单去掉第一段末尾剂型词，否则 `八宝丹` 会被切成 `八宝`），
    取不到任何剂型就返回 None（保持原样）。
    """
    text = str(name or "").strip()
    if "、" not in text:
        return None
    parts = _split_outside_parens(text)
    if len(parts) < 2:
        return None
    # 主名优先取第一段本身（八宝丹、一捻金 这类名字本身就带「丹/金」）；
    # 第一段带剂型词、后面各段却是另一种剂型时（消癌平丸/消癌平颗粒），再去掉末尾剂型词。
    base = parts[0]
    if not all(p.startswith(base) for p in parts):
        base = _strip_form_word(parts[0])
        if len(base) < 2 or not all(p.startswith(base) for p in parts):
            return None
    if len(base) < 2:
        return None
    forms: list[str] = []
    for part in parts:
        forms.extend(_leading_forms(part[len(base):]))
    forms = [f for f in dict.fromkeys(forms) if f]
    if not forms:
        return None
    return base, forms


def split_name_form(name: str, column_form: str) -> tuple[str, str]:
    """把「药名里的剂型信息」并到剂型字段。

    - 并写名：`云南白药、云南白药片(胶囊)` → 名字 `云南白药`，剂型 `片、胶囊`
    - 括号剂型：`金莲花片（胶囊、颗粒、口服液、软胶囊）` → 名字 `金莲花片`，
      剂型 `片、胶囊、颗粒、口服液、软胶囊`
    括号不是剂型（曾用名、规格、表达系统）时原样返回。
    """
    text = str(name or "").strip()
    enumerated = split_enumeration_name(text)
    if enumerated:
        base, enum_forms = enumerated
        own = [x.strip() for x in _FORM_SPLIT_RE.split(str(column_form or "")) if x.strip()]
        return base, "、".join(dict.fromkeys(own + enum_forms))

    match = _TRAILING_PAREN_RE.search(text)
    if not match or not is_form_list(match.group(1)):
        return text, column_form
    paren_forms = [x.strip() for x in _FORM_SPLIT_RE.split(match.group(1)) if x.strip()]
    base = text[:match.start()].strip()
    own = [x.strip() for x in _FORM_SPLIT_RE.split(str(column_form or "")) if x.strip()]
    if not own:
        suffix = _FORM_TOKEN_RE.search(base)
        if suffix:
            own = [suffix.group(0)]
    forms = list(dict.fromkeys(own + paren_forms))
    return base or text, "、".join(forms)


def primary_drug_class(raw: str) -> str:
    """药品分类只取第一段（商保表里是 "A/B/C/D" 长路径）。"""
    return re.sub(r"\s+", "", str(raw or "")).split("/")[0]


_SPEC_MARK_RE = re.compile(r"^[（(]?[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩIVXivxX0-9\s\.\-、型]+[)）]?$")


def _newline_inside_parens(text: str) -> bool:
    """换行是不是发生在括号里（说明只是折行，不是写了两个药）。

    例如 `复方氨基酸（18AA、18AA-Ⅰ、⏎18AA-Ⅱ、18AA-Ⅲ）` 是一个名字被折成两行；
    而 `中/长链脂肪乳（C8-24）⏎中/长链脂肪乳（C8-24Ve）` 是两个名字。
    """
    depth = 0
    for ch in text:
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        elif ch == "\n" and depth > 0:
            return True
    return False


def _tile_known(text: str, vocab: set[str]) -> list[str] | None:
    """把没有换行的拼接串按词表从左切开（最长优先），要求完整覆盖且每段 >=3 字。"""
    out: list[str] = []
    i = 0
    while i < len(text):
        hit = ""
        for j in range(len(text), i + 2, -1):
            if text[i:j] in vocab:
                hit = text[i:j]
                break
        if not hit:
            return None
        out.append(hit)
        i += len(hit)
    return out if len(out) >= 2 else None


def split_concat_names(raw: str, vocab: set[str], form_by_name: dict[str, str] | None = None) -> list[str]:
    """一格写了多个药名时拆开（2017 版常见，2019 起会拆成相邻两行）。

    判据全部来自映射表/目录本身：
    1. `[别名]` 这种目录规范写法永不拆；
    2. 换行落在括号里 → 只是折行，拼回一个名字；
    3. 按换行切后，每一段都必须是已知药名（映射表或目录里独立成行的名字）；
    4. 去掉首项前缀后只剩规格标记（Ⅰ/Ⅱ/型/(30R)）时，判为同一药的多规格，
       收成主名（`单硝酸异山梨酯（Ⅰ、Ⅱ、Ⅲ、Ⅳ）` 在映射表里就是一个血脉）；
    5. 其余不满足的，原样拼回。
    真复方（阿莫西林舒巴坦、布地奈德福莫特罗）分项不是已知药名，不会被拆。
    """
    text = str(raw or "").strip()
    if not text:
        return []
    if "[" in text or "【" in text:
        return [text]
    if "\n" not in text:
        # 没有换行的拼接名（二甲双胍二甲双胍Ⅱ、补液盐Ⅰ补液盐Ⅱ补液盐Ⅲ）
        tiled = _tile_known(normalize_text_key(text), vocab)
        if not tiled:
            return [text]
        head = tiled[0]
        if not all(len(p) >= 3 and p.startswith(head) for p in tiled[1:]):
            return [text]            # 不是「同一药 + 规格/剂型」的写法，当成复方或原名不动
        forms = {(form_by_name or {}).get(p, "") for p in tiled}
        forms.discard("")
        if not forms:
            return [text]            # 词表里查不到剂型，不敢动
        if len(forms) > 1:
            return tiled             # 剂型不同 → 是两个独立条目
        return [head]                # 剂型相同 → 同一药的多规格，收成主名
    if _newline_inside_parens(text):
        return [text.replace("\n", "")]
    parts = [normalize_text_key(p) for p in text.split("\n") if p.strip()]
    if len(parts) < 2:
        return [text.replace("\n", "")]
    if all(len(p) >= 3 and p in vocab for p in parts):
        return parts
    head, tails = parts[0], parts[1:]
    if len(head) >= 3 and head in vocab and all(len(p) > len(head) and p.startswith(head) for p in tails):
        if all(_SPEC_MARK_RE.match(p[len(head):]) for p in tails):
            return [head]
    return ["".join(parts)]


def catalog_paths(catalog_dir: str) -> list[tuple[int, str]]:
    """返回 [(目录版本年, 路径)]，年份从文件名里取。"""
    out = []
    if not os.path.isdir(catalog_dir):
        logger.error("目录不存在: %s", catalog_dir)
        return out
    for name in sorted(os.listdir(catalog_dir)):
        # ~$xxx.xlsx 是 Excel 打开文件时留的锁文件，不是数据
        if name.startswith(("~$", ".")):
            continue
        if not name.lower().endswith((".xlsx", ".xlsm")):
            continue
        m = re.search(r"(20\d{2})", name)
        if not m or int(m.group(1)) not in EDITION_MAP:
            logger.warning("跳过文件名里没有可识别年份的文件: %s", name)
            continue
        out.append((int(m.group(1)), os.path.join(catalog_dir, name)))
    return out


def _column_index(header: list[str]) -> dict[str, int]:
    idx = {}
    for key, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in header:
                idx[key] = header.index(alias)
                break
    return idx


def _class_from_row(row) -> str:
    """甲乙类：2017 版把「甲/乙」单独放一列，其余版本写在「编号」里（乙 12 / 乙 ★(10)）。"""
    for value in row:
        if value is None:
            continue
        text = str(value).strip()
        if text in _ALL_CLASSES:
            return text
        m = re.match(r"^([甲乙丙])类$", text) or re.match(r"^([甲乙丙])\s*\d", text)
        if m:
            return m.group(1)
    return ""


def execution_for_record(rec: dict) -> tuple[str, str, str]:
    """返回 (执行年, 执行日期, 目录版本年)。

    2009年版是分步执行：甲类各统筹地区2009年12月起执行；乙类由各省在
    2010-03-31前发布本地目录、统筹地区最迟2010-06-30前更新数据库，不能
    记成2009-01-01或统一的2010-01-01。2004年版发布后由各地年内落地，
    与2017版一样只记到年；2000年版文件说明明确发布/施行日期为2000-05-25。
    """
    if rec.get("edition") == 2009:
        if rec.get("insurance_category") == "甲":
            return "2009", "2009年12月", "2009"
        return "2010", "2010年", "2009"
    return EDITION_MAP[rec["edition"]]


def normalize_old_west_forms(form: str, form_alias: dict[str, str]) -> list[str]:
    """2000/2004/2009 西药的一格常同时写多个具体剂型，拆成凡例归类后的剂型。

    只有每个拆分片段都能确认（本身已是归类名，或能在剂型归并表找到）才拆；
    整理文件的断词残片（如“缓释片、剂”）保持原样，不猜。
    """
    text = str(form or "").strip()
    if not text:
        return [""]
    groups = set(form_alias.values())
    exact = normalize_text_key(text)
    if exact in form_alias:
        return [form_alias[exact]]
    if exact in groups:
        return [exact]
    pieces = [piece.strip() for piece in re.split(r"[、，,;；/\r\n]+", text) if piece.strip()]
    mapped = []
    for piece in pieces:
        key = normalize_text_key(piece)
        target = form_alias.get(key, key if key in groups else "")
        if not target:
            return [text]
        if target not in mapped:
            mapped.append(target)
    return mapped or [text]


def read_catalog_workbook(path: str, edition: int,
                          form_alias: dict[str, str] | None = None) -> tuple[list[dict], Counter]:
    """读一个年度目录，返回 (药品行, 统计)。层级行（只有分类没有药名）用于补分类，不成行。

    单元格里的名字原样保留（可能含换行，代表一格写了多个药名），
    拆分在读完所有年度后统一做——见 ``expand_concat_records``。
    西药的剂型按凡例「合并归类的剂型」归一（片剂→口服常释剂型、注射液→注射剂…）。
    """
    records: list[dict] = []
    stats = Counter()
    alias = form_alias or {}
    wb = load_workbook(path, data_only=True, read_only=True)
    try:
        for ws in wb.worksheets:
            catalog_type = sheet_catalog_type(ws.title)
            if not catalog_type:
                stats[f"跳过sheet:{ws.title}"] += 1
                continue
            ws.reset_dimensions()  # 旧版整理文件的 dimension 记录为 1 列
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                continue
            header = [("" if h is None else str(h).strip()) for h in rows[0]]
            idx = _column_index(header)
            if "name" not in idx:
                stats["缺药品名称列的sheet"] += 1
                continue
            current_class = ""
            current_part = "中成药" if sheet_is_tcm(ws.title) else "西药"
            for row in rows[1:]:
                part = get_val(row, idx.get("part", -1))
                if part:
                    if "中成药" in part:
                        current_part = "中成药"
                    elif "西药" in part:
                        current_part = "西药"
                drug_class = get_val(row, idx.get("drug_class", -1))
                if drug_class and drug_class not in _ALL_CLASSES:
                    current_class = primary_drug_class(drug_class)
                name = get_val(row, idx["name"])
                if not name:
                    stats["层级行"] += 1
                    continue
                form = get_val(row, idx.get("dosage_form", -1))
                if form and current_part == "西药":
                    form_key = normalize_text_key(form)
                    if form_key in alias and alias[form_key] != form:
                        stats["剂型按凡例归一"] += 1
                        form = alias[form_key]
                base_record = {
                    "edition": edition,
                    "sheet": ws.title,
                    "catalog_type": catalog_type,
                    "name": name,
                    "dosage_form": form,
                    "part": current_part,
                    "drug_class": current_class,
                    "insurance_category": _class_from_row(row),
                    "restriction": _clean_text(get_val(row, idx.get("restriction", -1))),
                    "price": _clean_field(get_val(row, idx.get("price", -1))),
                    "brand_name": _clean_field(get_val(row, idx.get("brand_name", -1))),
                    "holder": _clean_field(get_val(row, idx.get("holder", -1))),
                    "licensee": _clean_field(get_val(row, idx.get("licensee", -1))),
                    "validity": _clean_field(get_val(row, idx.get("validity", -1))),
                }
                forms = [form]
                if edition <= 2009 and current_part == "西药":
                    forms = normalize_old_west_forms(form, alias) if alias else [form]
                    if forms != [form] or (form and normalize_text_key(form) in alias):
                        stats["剂型按凡例归一"] += 1
                    if len(forms) > 1:
                        stats["旧版复合剂型拆分"] += 1
                for item_form in forms:
                    item = dict(base_record)
                    item["dosage_form"] = item_form
                    records.append(item)
    finally:
        wb.close()
    return records, stats


# ============ 名称归一（跨年改名） ============
def load_catalog_name_map(csv_path: str) -> tuple[dict, dict, set, dict]:
    """从「药品归一映射表」建索引。

    - ``by_key``： (版本年, 药名键, 剂型键) -> 规范名/剂型，用于精确归一。
    - ``by_year_name``： (版本年, 药名键) -> {(剂型键, 规范名, 规范剂型)}，用于**目录里没有剂型列**
      的情况（中成药、协议期内谈判药品、竞价药品、商保）。只有一个候选时才采用，避免撞车。
    - ``vocab``： 映射表里出现过的全部药名（规范化），用来识别「一格写了两个药名」。

    每一行是一个药品「血脉」，列出它逐年叫什么；只在同一剂型内合并，避免把
    「口服常释剂型」和后来的「片剂」硬并成一个（跨剂型合并会误伤）。
    """
    if not os.path.exists(csv_path):
        logger.warning("未找到药品归一映射表，跳过跨年改名合并: %s", csv_path)
        return {}, {}, set(), {}
    with open(csv_path, encoding="gb18030", newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        return {}, {}, set(), {}
    header = rows[0]
    years = [int(h[:4]) for h in header[2:] if h[:4].isdigit() and h.endswith("通用名")]
    candidates: dict[tuple[int, str, str], set] = defaultdict(set)
    vocab: set[str] = set()
    form_by_name: dict[str, str] = {}
    for row in rows[1:]:
        pairs = []
        for i, year in enumerate(years):
            name_i, form_i = 2 + i * 2, 3 + i * 2
            name = row[name_i].strip() if name_i < len(row) else ""
            form = row[form_i].strip() if form_i < len(row) else ""
            if name:
                pairs.append((year, name, form))
                vocab.add(normalize_text_key(name))
                if form:
                    form_by_name[normalize_text_key(name)] = normalize_text_key(form)
        if not pairs:
            continue
        by_form: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
        for year, name, form in pairs:
            by_form[normalize_text_key(form)].append((year, name, form))
        for form_key, items in by_form.items():
            latest = max(items, key=lambda x: x[0])
            canonical = (normalize_text_key(latest[1]), form_key, latest[1], latest[2])
            for year, name, form in items:
                candidates[(year, normalize_text_key(name), form_key)].add(canonical)

    by_key: dict[tuple[int, str, str], dict] = {}
    by_year_name: dict[tuple[int, str], set] = defaultdict(set)
    ambiguous = 0
    for key, canonicals in candidates.items():
        if len(canonicals) > 1:
            ambiguous += 1
            continue
        edition, orig_name_key, _orig_form_key = key
        name_key, form_key, display_name, display_form = next(iter(canonicals))
        entry = {
            "key": f"{name_key}|{form_key}",
            "generic_name": display_name,
            "dosage_form": display_form or "",
        }
        by_key[key] = entry
        by_year_name[(edition, orig_name_key)].add(
            (form_key, entry["key"], display_name, entry["dosage_form"]))
    if ambiguous:
        logger.warning("归一映射表里有 %d 个 (年份|药名|剂型) 指向多个规范名，已跳过", ambiguous)
    logger.info("归一映射表载入 %d 条 (年|名|剂型) 映射、%d 个 (年|名) 索引、%d 个药名",
                len(by_key), len(by_year_name), len(vocab))
    return by_key, by_year_name, vocab, form_by_name


def load_name_map(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        logger.warning("未找到名称映射表，将按原始名称建库: %s", path)
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("根节点不是对象")
        valid = {}
        for old_key, item in data.items():
            if isinstance(item, dict) and item.get("canonical_key"):
                valid[normalize_key_string(old_key)] = item
        logger.info("名称映射表加载成功: %d 条", len(valid))
        return valid
    except Exception as exc:  # noqa: BLE001
        logger.error("名称映射表加载失败，按原始名称建库: %s", exc)
        return {}


# ============ 建库 ============
def build_dictionary(records: list[dict], catalog_map: dict, name_map: dict,
                     year_name_map: dict | None = None,
                     form_alias: dict[str, str] | None = None) -> tuple[dict, Counter]:
    db: dict[str, dict] = {}
    stats = Counter()
    pending_aliases: dict[str, set[str]] = defaultdict(set)
    year_name_map = year_name_map or {}

    for rec in records:
        edition = rec["edition"]
        exec_year, exec_date, catalog_year = execution_for_record(rec)
        # 药名末尾括号是剂型清单时，名字去掉括号、剂型=自带+括号（凡例：中成药剂型不单列）
        display_raw, form = split_name_form(rec["name"], rec["dosage_form"])
        if display_raw != rec["name"]:
            stats["括号剂型并入剂型字段"] += 1
        name_key = normalize_text_key(display_raw)
        canonical = catalog_map.get((edition, name_key, normalize_text_key(form))) if form else None
        if not form:
            # 剂型**不再取映射表**（各年映射口径不一致，会把片剂/胶囊的进医保时间搞乱）；
            # 映射表只用来「改名」，剂型一律从药名推断，再按凡例归一。
            candidates = year_name_map.get((edition, name_key)) or set()
            if len(candidates) == 1:
                _fk, canonical_key, canonical_name, _cf = next(iter(candidates))
                if canonical_name and canonical_name != display_raw:
                    canonical = {"key": canonical_key, "generic_name": canonical_name,
                                 "dosage_form": ""}
                    stats["名称由映射表归一"] += 1
            form = infer_dosage_form(display_raw)
            if form:
                stats["剂型由推断补"] += 1
        # 西药的剂型一律按凡例归一（片剂/胶囊剂 → 口服常释剂型）。
        # 映射表里已经写成「胶囊剂」的也要拉回来，否则同一个药会被拆成两个 key。
        if rec.get("part") == "西药" and form_alias and form:
            mapped_form = form_alias.get(normalize_text_key(form))
            if mapped_form and mapped_form != form:
                stats["剂型按凡例归一"] += 1
                form = mapped_form
                if canonical:
                    canonical = dict(canonical)
                    canonical["key"] = (f"{normalize_text_key(canonical['generic_name'])}"
                                        f"|{normalize_text_key(mapped_form)}")
                    canonical["dosage_form"] = mapped_form
        form_key = normalize_text_key(form)
        raw_key = f"{name_key}|{form_key}"
        if canonical:
            key = canonical["key"]
            display_name = canonical["generic_name"]
            display_form = canonical["dosage_form"]
        else:
            key = raw_key
            display_name = display_raw
            display_form = form

        mapped = name_map.get(raw_key) or name_map.get(key)
        if mapped:
            mapped_key = normalize_key_string(str(mapped.get("canonical_key") or ""))
            if mapped_key and mapped_key != key:
                stats["人工映射改名"] += 1
                key = mapped_key
                name_part, _sep, form_part = mapped_key.partition("|")
                display_name, display_form = name_part, form_part
            for alias in mapped.get("aliases") or []:
                alias = str(alias).strip()
                if alias:
                    pending_aliases.setdefault(key, set()).add(alias)

        entry = db.get(key)
        if entry is None:
            entry = {
                "generic_name": display_name,
                "dosage_form": display_form,
                "drug_class": "",
                "insurance_category": "",
                "catalog_type": rec["catalog_type"],
                "price_medical_insurance": "",
                "restriction_timeline": {},
                "execution_dates": {},
                "catalog_years": {},
                "aliases": [],
                "alias_keys": [],
            }
            db[key] = entry
        elif rec["catalog_type"] == "基本医保":
            entry["catalog_type"] = "基本医保"

        restriction = rec["restriction"] if rec["restriction"] not in _EMPTY_MARKS else ""
        restriction = restriction or "无限制"
        entry["restriction_timeline"][exec_year] = restriction
        entry["execution_dates"][exec_year] = exec_date
        entry["catalog_years"][exec_year] = catalog_year

        if rec["drug_class"]:
            entry["drug_class"] = rec["drug_class"]
        if rec["insurance_category"]:
            entry["insurance_category"] = rec["insurance_category"]
        if rec["price"]:
            entry["price_medical_insurance"] = rec["price"]
        if rec["catalog_type"] == "商业健康保险创新药":
            for src, dst in (("brand_name", "brand_name"), ("holder", "holder_name"),
                             ("licensee", "licensee"), ("validity", "validity")):
                if rec[src]:
                    entry[dst] = rec[src]

        if display_name and rec["name"] != display_name:
            if rec["name"] not in entry["aliases"]:
                entry["aliases"].append(rec["name"])
        if raw_key != key and raw_key not in entry["alias_keys"]:
            entry["alias_keys"].append(raw_key)

    for key, info in db.items():
        timeline = info.get("restriction_timeline") or {}
        years = sorted([y for y in timeline if y.isdigit()], key=int)
        if not years:
            stats["无时间轴键"] += 1
            continue
        info["restriction_timeline"] = {y: timeline[y] for y in years}
        info["execution_dates"] = {y: info["execution_dates"].get(y, f"{y}年") for y in years}
        info["catalog_years"] = {y: info["catalog_years"].get(y, "") for y in years}
        info["first_year"] = years[0]
        info["first_execution_date"] = info["execution_dates"][years[0]]
        info["latest_restriction"] = info["restriction_timeline"][years[-1]]
        info["latest_execution_date"] = info["execution_dates"][years[-1]]
        info["aliases"] = sorted({
            a for a in [*info.get("aliases", []), *pending_aliases.get(key, set())]
            if a and "|" not in a and normalize_text_key(a) != normalize_text_key(info["generic_name"])
        })
        info["alias_keys"] = sorted(k for k in set(info.get("alias_keys", [])) if k and k != key)

    return db, stats


def expand_concat_records(records: list[dict], base_vocab: set[str],
                          form_by_name: dict[str, str] | None = None) -> tuple[list[dict], Counter]:
    """把「一格写了多个药名」的行拆成多行；词表 = 映射表药名 + 目录里独立成行的药名。"""
    vocab = set(base_vocab)
    for rec in records:
        if "\n" not in rec["name"]:
            vocab.add(normalize_text_key(rec["name"]))
    stats = Counter()
    out: list[dict] = []
    for rec in records:
        names = split_concat_names(rec["name"], vocab, form_by_name)
        if not names:
            continue
        if len(names) > 1:
            stats["一格多名已拆"] += 1
        elif normalize_text_key(names[0]) != normalize_text_key(rec["name"]):
            stats["多规格收成主名"] += 1
        for name in names:
            row = dict(rec)
            row["name"] = name
            out.append(row)
    return out, stats


def main():
    parser = argparse.ArgumentParser(description="从年度医保目录 Excel 生成 nhi_dictionary.json")
    parser.add_argument("--catalog-dir", default=DEFAULT_CATALOG_DIR, help="年度目录 xlsx 所在目录")
    parser.add_argument("--map-csv", default=DEFAULT_MAP_CSV, help="药品归一映射表.csv")
    parser.add_argument("--out", default=DEFAULT_OUTPUT, help="输出 JSON 路径")
    args = parser.parse_args()

    paths = catalog_paths(args.catalog_dir)
    if not paths:
        logger.error("没有找到任何年度目录文件，退出。")
        return
    logger.info("发现 %d 个年度目录: %s", len(paths), [f"{y}" for y, _ in paths])

    catalog_map, year_name_map, name_vocab, form_by_name = load_catalog_name_map(args.map_csv)
    form_alias = load_form_alias(args.catalog_dir)
    name_map = load_name_map(NAME_MAP_PATH)

    records: list[dict] = []
    for edition, path in paths:
        part, stats = read_catalog_workbook(path, edition, form_alias)
        records.extend(part)
        skipped = sum(v for k, v in stats.items() if k.startswith("跳过sheet"))
        logger.info("  %s (%d版): 药品行 %d，剂型按凡例归一 %d，跳过非目录 sheet %d",
                    os.path.basename(path), edition, len(part),
                    stats.get("剂型按凡例归一", 0), skipped)

    records, split_stats = expand_concat_records(records, name_vocab, form_by_name)
    if split_stats:
        logger.info("一格多名处理: %s", dict(split_stats))

    db, stats = build_dictionary(records, catalog_map, name_map, year_name_map, form_alias)

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(db.items())), f, ensure_ascii=False, indent=2)

    logger.info("=" * 60)
    logger.info("药品行合计: %d", len(records))
    logger.info("收录药品(按剂型区分): %d", len(db))
    logger.info("剂型为空: %d", sum(1 for k in db if k.endswith("|")))
    logger.info("时间轴层数分布: %s", dict(sorted(Counter(
        len(v["restriction_timeline"]) for v in db.values()).items())))
    logger.info("甲乙类: %s", dict(Counter(v["insurance_category"] for v in db.values())))
    logger.info("目录类型: %s", dict(Counter(v["catalog_type"] for v in db.values())))
    if stats:
        logger.info("建库统计: %s", dict(stats))
    logger.info("文件已生成: %s", args.out)


if __name__ == "__main__":
    main()
