"""从医保局 PDF 的“说明书全部适应症”块按编号正则拆分；不调用大模型。"""
import re
import unicodedata
import pymupdf


_DECLARATION_COND_RE = re.compile(r"(?<!\d)\d{1,2}\.\s*20\d{2}年\d{1,2}月(?:\d{1,2}日)?[^。]*。")


def _strip_declaration_conditions(block: str) -> str:
    """删掉插在适应症中间的“申报条件”编号句，保留跨页续行。"""
    return _DECLARATION_COND_RE.sub("", block)


# NFKC 不覆盖这批康熙部首/兼容部首，只能显式映射（说明书 PDF 里高频出现）
_RADICAL_OVERRIDE = {
    "\u2edb": "风", "\u2ec4": "西", "\u2e85": "见", "\u2ed3": "长",
    "\u2ed4": "门", "\u2ee2": "马", "\u2ec9": "贝", "\u2ed8": "青",
    "\u2edc": "飞", "\u2edd": "食", "\u2ed1": "鬲", "\u2e8c": "小",
}


def _normalize_compat(text: str) -> str:
    """老 PDF 常把“用/入/门”写成康熙部首或兼容汉字，先归一化再匹配。"""
    out = []
    for ch in str(text or ""):
        code = ord(ch)
        if ch in _RADICAL_OVERRIDE:
            out.append(_RADICAL_OVERRIDE[ch])
        elif 0x2E80 <= code <= 0x2FDF or 0xF900 <= code <= 0xFAFF:
            out.append(unicodedata.normalize("NFKC", ch))
        else:
            out.append(ch)
    return "".join(out)


_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩"
_CIRCLED_RE = re.compile(rf"[{_CIRCLED}]")


def _split_circled(part: str) -> list[str]:
    """把【3】非小细胞肺癌：①非鳞状…②鳞状… 拆成两条，保留共同前缀。"""
    if len(_CIRCLED_RE.findall(part)) < 2:
        return [part]
    pieces = re.split(rf"(?=[{_CIRCLED}])", part)
    head = pieces[0].strip()
    subs = [p.strip() for p in pieces[1:] if p.strip()]
    return [(head + p) if head else p for p in subs]


_NUMBER_STYLES = (
    re.compile(r"【\s*(\d{1,2})\s*】"),
    re.compile(r"\[\s*(\d{1,2})\s*\]"),
    re.compile(r"(?<![\d.])(\d{1,2})\s*[.、]"),
    # 不把「HIV-1）」「（1）」这类缩写/括注里的数字当列表编号
    re.compile(r"(?<![\dA-Za-z.．\-（(])(\d{1,2})\s*[)）]"),
    re.compile(r"[（(]\s*(\d{1,2})\s*[）)]"),
)


def _split_by_number_style(block: str, pattern) -> list[str] | None:
    matches = list(pattern.finditer(block))
    if len(matches) < 2:
        return None
    # “其中包括：1）…2）…”是同一适应症下的子条件，不能拆成独立适应症
    prefix = block[:matches[0].start()]
    if re.search(r"(?:包括|如下|以下|下列|其中)[^。；;]{0,80}[：:]$", prefix):
        return None
    if re.search(r"(?:患者|人群|病例)[：:]$", prefix):
        return None
    selected, expected = [], 1
    for match in matches:
        try:
            num = int(match.group(1))
        except (IndexError, ValueError):
            continue
        if num == expected:
            selected.append(match)
            expected += 1
    if len(selected) < 2:
        return None
    parts = []
    for idx, match in enumerate(selected):
        end = selected[idx + 1].start() if idx + 1 < len(selected) else len(block)
        parts.append(block[match.start():end].strip())
    return parts


_HEADING_RE = re.compile(r"【[^】\d]{2,20}】|\[[^\]\d]{2,20}\]")
_HEADING_OK_RE = re.compile(r"(癌|瘤|病|综合征|肌无力|联合治疗|单药治疗|适应症|功能主治|治疗方案)")
# 说明书里的「章节名」不是适应症标题：正文里常有「（见【临床试验】章节…）」，
# 当成标题会拆出一行【临床试验】
_NON_INDICATION_HEADINGS = {
    "临床试验", "注意事项", "药理毒理", "药理作用", "药代动力学", "用法用量", "不良反应",
    "禁忌", "警告", "包装", "贮藏", "有效期", "执行标准", "批准文号", "生产企业", "成份",
    "成分", "性状", "规格", "特殊人群", "药物过量", "药物相互作用", "孕妇及哺乳期妇女用药",
    "儿童用药", "老年用药", "贮藏条件", "说明书", "附件", "参考文献",
}


def _heading_matches(block: str):
    out = []
    for m in _HEADING_RE.finditer(block):
        text = m.group(0)
        inner = text.strip("【】[]")
        if inner in _NON_INDICATION_HEADINGS:
            continue
        # 【…】是强标题；[…]只认含中文的病名，避免把 [CPS]/[MSI-H] 当标题
        if text.startswith("【") or re.search(r"[\u4e00-\u9fa5]", inner):
            out.append(m)
    return out


def _split_by_headings(block: str) -> list[str] | None:
    matches = _heading_matches(block)
    if len(matches) < 2:
        return None
    starts = [m.start() for m in matches]
    parts = [block[a:b].strip() for a, b in zip(starts, starts[1:] + [len(block)])]
    # 去掉紧挨着下一个【标题】之前残留的序号，如“…。2.”
    parts = [re.sub(r"\d+\s*[.、]?\s*$", "", p).strip() for p in parts]
    prefix = re.sub(r"\d+[.、]?$", "", block[:starts[0]].strip()).strip()
    if not prefix.endswith("："):
        prefix = ""
    expanded = []
    for part in parts:
        heading_match = _HEADING_RE.match(part)
        heading = (heading_match.group(0).strip("【】[]") if heading_match else "")
        if heading in {"联合治疗", "单药治疗"}:
            # 疾病为主：把“非小细胞肺癌：”前缀补回去；单药治疗后面的其他病名再按标签拆开
            for sub in (_split_by_labels(part) or [part]):
                if _HEADING_RE.match(sub) and prefix:
                    sub = prefix + sub
                expanded.append(sub)
            continue
        for sub in _split_circled(part):
            labelled = _split_by_labels(sub)
            expanded.extend(labelled if labelled else [sub])
    return expanded


def _split_by_disease_before_product(block: str) -> list[str] | None:
    """病名直接接“本品”（没有冒号/编号）的说明书，如“宫颈癌本品适用于…”。"""
    parts = [p.strip() for p in re.split(
        r"(?<=[。；;])\s*(?=[\u4e00-\u9fa5A-Za-z0-9\-/（）()]{2,20}本品)", block) if p.strip()]
    return parts if len(parts) >= 2 else None


def _split_by_labels(block: str) -> list[str] | None:
    parts = [p.strip() for p in re.split(
        r"(?<=[。；;])\s*(?=[\u4e00-\u9fa5A-Za-z0-9\-/]{2,20}[：:])", block) if p.strip()]
    return parts if len(parts) >= 2 else None


def _split_by_disease_label(part: str) -> list[str]:
    """在「疾病名：」处再切一刀。

    说明书常见结构是「非霍奇金淋巴瘤：1、…2、…。慢性淋巴细胞白血病：…」，编号只覆盖
    第一个大类，后面的大类没有编号；有的版本连编号都没有，只能靠「疾病名：」定位。
    """
    cuts = []
    # 只认「纯中文病名（可带一个英文缩写括注）+ 冒号」，避免把 "(CLL)患者类风湿关节炎（RA）："
    # 这类整段抓成标签。老 PDF 的「风」常写成康熙部首 ⻛，字符类要带上 U+2E80–U+2EFF。
    label_re = re.compile(
        r"([\u4e00-\u9fa5\u2E80-\u2EFF]{2,14})(?:[（(][A-Za-z0-9\-]{1,10}[）)])?[：:]"
    )
    last_cut = 0
    for m in label_re.finditer(part):
        if m.start(1) == 0:
            continue
        core_full = m.group(1)
        core_check = re.sub(r"[\u2E80-\u2EFF]", "", core_full)
        for _ in range(6):
            nxt = re.sub(r"^(?:联合|单药|用于|治疗|及|或|与|和|的|周期|期|个|患者|疾病)+", "", core_check)
            if nxt == core_check:
                break
            core_check = nxt
        if not _looks_like_disease_name(core_check):
            continue
        idx = part.rfind(core_check, m.start(1), m.end(1))
        cut = idx if idx >= 0 else m.start(1)
        # 前面只剩「【1】」这类小标题标记时不切，否则已按标题分好的段落会被再切碎
        if cut - last_cut < 4:
            continue
        cuts.append(cut)
        last_cut = cut
    if not cuts:
        return [part]
    out, prev = [], 0
    for cut in cuts:
        out.append(part[prev:cut])
        prev = cut
    out.append(part[prev:])
    return [x.strip() for x in out if x.strip()]


_INDICATION_BOILERPLATE_RE = re.compile(
    # 「附条件批准 / 替代终点 / 完全批准将取决于…」这几句是审批说明，不是适应症；
    # 说明书里常常紧跟在适应症后面，一拆就变成一条假适应症（吡咯替尼踩过）
    r"(?:附条件批准|替代终点|完全批准将取决于|长期临床获益)"
    r"|^(?:本适应症|该适应症|上述适应症|本品的?完全批准|本品批准)"
)
_TREATMENT_ANCHOR_RE = re.compile(r"(?:适用于|用于治疗|用于|联合)")


def _is_indication_piece(piece: str) -> bool:
    """这一段到底算不算适应症：套话不算；带治疗锚点、或本身就是病名才算。"""
    text = re.sub(r"\s+", "", str(piece or ""))
    if len(text) < 4:
        return False
    if _INDICATION_BOILERPLATE_RE.search(text):
        return False
    return bool(_TREATMENT_ANCHOR_RE.search(text) or _HAS_DISEASE_NAME_RE.search(text))


def _split_long_labeled_part(part: str) -> list[str]:
    """一个大类底下塞了多个无编号的适应症时，按句号再拆。

    只在「够长 + 至少 3 句」时才拆，避免把「包括……」这类子人群说明切碎。
    拆出来的套话句（附条件批准等）当场丢掉，别留到下一步变成假适应症。
    """
    if len(part) < 150:
        return [part]
    sentences = [s.strip() for s in part.split("。") if s.strip()]
    if len(sentences) < 3:
        return [part]
    kept = [s for s in sentences if not _INDICATION_BOILERPLATE_RE.search(s)]
    return kept


_HAS_DISEASE_NAME_RE = re.compile(r"(?:癌|瘤|病|症|炎|肌无力|哮喘|感染|纤维化|硬化|息肉)")


def _split_product_sentences(part: str) -> list[str]:
    """「3）华氏巨球蛋白血症（WM）成人患者。本品联合奥妥珠单抗，适用于：…滤泡性淋巴瘤…」
    这种：编号只覆盖前半个，后面还挂着一条没编号的适应症（常见于「联合 XX，适用于：」）。
    只在「。本品…」处切，且切出来的每段都要含病名，避免把一句说明拆成两行。
    """
    if "本品" not in part:
        return [part]
    segs = [s.strip() for s in re.split(r"(?<=。)(?=本品)", part) if s.strip()]
    if len(segs) < 2:
        return [part]
    if all(_HAS_DISEASE_NAME_RE.search(s) for s in segs):
        return segs
    return [part]


def _split_slash_names(pieces: list[str]) -> list[str]:
    """「慢性淋巴细胞白血病（CLL）/小淋巴细胞淋巴瘤（SLL）」这种一条里用斜杠并列两个病名，拆成两条。

    只在这几条都成立时拆：每段都以病名结尾、每段至少 3 个字。
    「结外NK/T细胞淋巴瘤」的左半边是「结外NK」（没有病名结尾）、「中/长链脂肪乳」不是病名，都不拆。
    """
    out: list[str] = []
    for piece in pieces:
        if "/" not in piece:
            out.append(piece)
            continue
        # 「和/或」「及/或」是并列连词，不是适应症斜杠分隔；否则会把
        # 「炎症和/或纤维化」错误切成两条（纤维化会被当成独立适应症）。
        if re.search(r"[和及与或]/[或和及与]", piece):
            out.append(piece)
            continue
        segs = [s.strip() for s in re.split(r"\s*/\s*", piece)]
        if any(s.startswith(("或", "及", "和", "与")) for s in segs):
            out.append(piece)
            continue
        if len(segs) >= 2 and all(len(s) >= 3 and _HAS_DISEASE_NAME_RE.search(s) for s in segs):
            out.extend(segs)
        else:
            out.append(piece)
    return out


def is_complete_indication_text(text: str) -> bool:
    """来源适应症是否为完整文本；截断的「……和」「……（见」不能进模型/导出。"""
    value = str(text or "").strip()
    if len(value) < 2:
        return False
    if re.match(r"^(?:或|及)", value):
        return False
    if re.search(r"[和或及与、；;：:，,（(【\[]$", value):
        return False
    for left, right in (("（", "）"), ("(", ")"), ("【", "】")):
        if value.count(left) != value.count(right):
            return False
    return True


def _split_numbered(block: str) -> list[str]:
    block = re.sub(r"\s+", "", block)
    block = _strip_declaration_conditions(block)
    # 【联合治疗】/【单药治疗】这类总标题优先整体成行，不按 ①② 拆
    generic_headings = [
        m.group(0) for m in _heading_matches(block) if m.group(0).strip("【】[]") in {"联合治疗", "单药治疗"}
    ]
    if len(generic_headings) >= 2:
        return _split_by_headings(block) or [block]
    # 编号样式按优先级依次尝试：有【1】就不用 [1]，有 [1] 就不用 1.，以此类推
    for pattern in _NUMBER_STYLES:
        parts = _split_by_number_style(block, pattern)
        if parts:
            return [sub for p in parts
                    for piece in _split_by_disease_label(p)
                    for sub in _split_circled(piece)]
    # 没有序号、只有【病名】/[病名] 小标题的说明书
    parts = _split_by_headings(block)
    if parts:
        return parts
    if len(_CIRCLED_RE.findall(block)) >= 2:
        return _split_circled(block)
    parts = _split_by_disease_before_product(block)
    if parts:
        return parts
    parts = _split_by_labels(block)
    if parts:
        return parts
    # 没有编号：只在“本品适用于/用于/与常规…联合用于”开头处拆，避免把
    # “包括……”这类子人群说明拆成独立适应症
    parts = [p.strip() for p in re.split(
        r"(?<=[。；;])\s*(?=(?:本品)?(?:适用于|用于|与常规治疗药物联合用于))", block) if p.strip()]
    return [sub for p in (parts or [block]) for sub in _split_circled(p)]


_DISEASE_SUFFIX_RE = re.compile(r"(?:癌|瘤|病|疮|炎|综合征|肌无力|哮喘|息肉|感染|紫癜|硬化|纤维化)$")
_ABBR_BRACKET_RE = re.compile(r"([\u4e00-\u9fa5A-Za-z0-9]{2,30})[（(][A-Za-z0-9\-]{2,10}[）)]")
_ABBR_LEAD_RE = re.compile(r"^(?:适用于|用于|降低|存在|疾病|进展|风险|的|在|对|合并)+")


def _looks_like_disease_name(text: str) -> bool:
    name = str(text or "").strip("：:，,、；;。 ")
    if not name or name in {"疾病", "病情", "病变", "患病"} or name.endswith("高疾病"):
        return False
    return bool(_DISEASE_SUFFIX_RE.search(name))


def _short(part: str) -> str:
    m_prefix = re.match(r"^([\u4e00-\u9fa5A-Za-z0-9\-/]{2,20})[：:]", part)
    if m_prefix and _looks_like_disease_name(m_prefix.group(1)):
        return m_prefix.group(1)

    m_heading = re.match(r"^(?:【([^】]+)】|\[([^\]]+)\])", part)
    if m_heading:
        heading = re.sub(r"\s+", "", m_heading.group(1) or m_heading.group(2) or "")
        if heading and not heading.isdigit():
            if heading in {"联合治疗", "单药治疗"}:
                return heading
            generic_headings = {"适应症", "功能主治", "用法用量", "用法", "治疗方案"}
            if heading not in generic_headings:
                return heading
            # “【联合治疗】/【单药治疗】”这类总标题，继续看后面的正文
            part = part[m_heading.end():].lstrip("：: ").strip()
    body = re.sub(r"^(?:【\d+】|\[\d+\]|[（(]?\d{1,2}\s*[)）.、:：]|[①②③④⑤⑥⑦⑧⑨⑩])", "", part).strip()
    short = re.split(r"本品|用于|适用|联合|（|\(", body, maxsplit=1)[0].strip()
    short = short.strip("：:，,、；;。 ")
    if not short:
        # “原发性免疫球蛋白A肾病（IgAN）”这类括号缩写：取括号前的病名
        m_abbr = _ABBR_BRACKET_RE.search(body)
        if m_abbr:
            candidate = _ABBR_LEAD_RE.sub("", m_abbr.group(1))
            if _looks_like_disease_name(candidate):
                short = candidate
    if short and not _looks_like_disease_name(short):
        cands = [
            c for c in re.findall(r"([\u4e00-\u9fa5]{2,12}(?:癌|瘤|病))", body)
            if not c.endswith(("疾病", "病情", "病变"))
        ]
        if "相关适应症" in body and len(set(cands)) >= 2:
            short = "其他癌症"
        elif cands:
            short = cands[0]
    if not short:
        candidates = re.findall(r"(?<=[，。；的性])([\u4e00-\u9fa5]{2,20}(?:癌|瘤|病))", body)
        if not candidates:
            candidates = re.findall(r"([\u4e00-\u9fa5]{2,12}(?:癌|瘤|病|疹|炎|哮喘))", body)
        if not candidates:
            candidates = re.findall(r"([\u4e00-\u9fa5A-Za-z0-9]{2,30}(?:疾病|肌无力|综合征|谱系疾病))", body)
        if candidates:
            short = candidates[-1]
    if not short:
        tail = re.sub(r"^本品(?:适用于|用于)?(?:治疗)?", "", body).split("。")[0]
        tail = re.split(r"[，,；;：:]", tail)[0].strip()
        tail = re.sub(r"的?(?:成人|儿童)?患者.*$", "", tail).strip()
        if 1 < len(tail) <= 20:
            short = tail
    short = re.sub(r"^本品(?:适用于|用于)?", "", short)
    for prefix in ("的", "治疗", "抗体阳性的", "成人", "儿童", "患者"):
        while short.startswith(prefix):
            short = short[len(prefix):]
    short = re.sub(r"^的", "", short)
    short = re.sub(r"\s+", "", short)
    if "非小细胞肺癌" in body:
        short = "非小细胞肺癌"
    elif "小细胞肺癌" in body:
        short = "小细胞肺癌"
    elif "胃或胃食管" in body or "胃及胃食管" in body:
        short = "胃癌"
    elif "食管" in short and "癌" in short:
        short = "食管癌"
    elif "胃" in short and "癌" in short:
        short = "胃癌"
    elif "微卫星" in body or "MSI" in body:
        short = "实体瘤"
    if "艾滋病" not in body and ("HIV" in body.upper() or "人类免疫缺陷病毒" in body):
        short = "HIV感染"
    cands = re.findall(r"([\u4e00-\u9fa5]{2,12}(?:癌|瘤|病))", body)
    if "相关适应症" in body and len(set(cands)) >= 2:
        short = "其他癌症"
    for prefix in ("复发或转移性", "复发或难治性", "不可切除或转移性", "局部晚期或转移性", "晚期", "经典型"):
        if short.startswith(prefix):
            short = short[len(prefix):]
    short = re.sub(r"^[①②③④⑤⑥⑦⑧⑨⑩]\s*", "", short)
    return short.strip("：:，,、；;。 ")


# ===== 简称碎片修复：只靠后缀类和结构边界，不依赖病名词典 =====
DISEASE_TAIL = r"癌|瘤|病|炎|疹|哮喘|息肉|综合征|肌无力|感染|疮|紫癜|硬化|纤维化"
_DISEASE_TAIL_RE = re.compile(DISEASE_TAIL)
# 候选片段里出现这些词，说明抓到的是修饰语/治疗过程，不是病名
_BAD_IN_CANDIDATE = (
    "无法", "充分", "不能", "控制", "药物", "疾病", "该病", "此病", "本病",
    "既往", "失败", "进展", "化疗",
)
_CANDIDATE_STOP_CHARS = set("的和与及或，、；。：:（）()“”\"' 0123456789")
_CN_CHAR_RE = re.compile(r"[\u4e00-\u9fa5·]")
_TREATMENT_ANCHOR_RE = re.compile(r"(?:联合)?(?:适用于|用于治疗|用于)")
_VERB_TAIL_RE = re.compile(r"(?:联合|治疗|用于|适用于|接受|患有|诊断为)$")
# 病名后缀后面允许跟的字/词；跟“激酶/受体/蛋白”说明只是词根
_RIGHT_OK_RE = re.compile(
    r"^(?:$|患者|成人|儿童|儿科|的|，|、|；|。|（|\(|及|和|或|等|相关|治疗|一线|二线|三线|围|术后|期|用|联|单|以|后|前|,)"
)
_LEFT_TRIM = ("成年", "成人", "儿童", "的", "期", "、")
_STAGE_PREFIXES = (
    "复发或转移性", "不可切除或转移性", "不可切除或晚期", "局部晚期或转移性",
    "复发性局部晚期或转移性", "原发性晚期或复发性", "转移性", "复发性", "局部晚期", "晚期", "经典型",
)
_PATIENT_TAIL_RE = re.compile(r"(?:儿科及成人|儿童及成人|成人及儿童|成人|儿童|儿科|老年)?患者$")
_DISEASE_TOKEN_RE = re.compile(rf"[\u4e00-\u9fa5]{{2,12}}(?:{DISEASE_TAIL})")
_ASCII_RE = re.compile(r"[A-Za-z]")


def _clean_for_short(full) -> str:
    text = re.sub(r"^[【\[]?\d{1,2}[】\])）.、:：]?", "", str(full or "").strip())
    return re.sub(r"[（(][^）)]*[）)]", "", text)


def strip_short_patient_tail(short: str) -> str:
    return _PATIENT_TAIL_RE.sub("", str(short or "").strip()).strip()


def _extend_left(text: str, end: int) -> int:
    i = end
    while i > 0:
        ch = text[i - 1]
        if not _CN_CHAR_RE.match(ch) or ch in _CANDIDATE_STOP_CHARS:
            break
        if _VERB_TAIL_RE.search(text[max(0, i - 2):i]):
            break
        i -= 1
    return i


def _first_disease_in(text: str) -> str:
    for m in _DISEASE_TAIL_RE.finditer(text):
        if not _RIGHT_OK_RE.match(text[m.end():]):
            continue
        start = _extend_left(text, m.start())
        candidate = text[start:m.end()]
        for prefix in _LEFT_TRIM:
            if candidate.startswith(prefix):
                candidate = candidate[len(prefix):]
        if len(candidate) < 2 or any(bad in candidate for bad in _BAD_IN_CANDIDATE):
            continue
        extra, end = "", m.end()
        while True:
            connector = re.match(
                rf"(伴|合并|及|和|或)([\u4e00-\u9fa5·]{{1,10}}?(?:{DISEASE_TAIL}))", text[end:]
            )
            if not connector:
                break
            extra += connector.group(1) + connector.group(2)
            end += connector.end()
        return candidate + extra
    return ""


def _normalize_short_candidate(candidate: str, full) -> str:
    if "相关适应症" in str(full) and len(set(_DISEASE_TOKEN_RE.findall(str(full)))) >= 2:
        return "其他癌症"
    if ("艾滋病" not in str(full)
            and ("HIV" in str(full).upper() or "人类免疫缺陷病毒" in str(full))):
        return "HIV感染"
    for prefix in _STAGE_PREFIXES:
        if candidate.startswith(prefix):
            candidate = candidate[len(prefix):]
            break
    if "非小细胞肺癌" in candidate:
        return "非小细胞肺癌"
    if "小细胞肺癌" in candidate:
        return "小细胞肺癌"
    return candidate


def disease_short_from_full(full) -> str:
    """从一个分段后的适应症里取病名：括号同位语 → 治疗动词后 → 后缀+边界。"""
    text = _clean_for_short(full)
    anchor = _TREATMENT_ANCHOR_RE.search(text)
    tails = []
    if anchor:
        tails.append(text[anchor.end():])
    tails.append(text)
    for tail in tails:
        got = _first_disease_in(tail)
        if got:
            return _normalize_short_candidate(got, full)
    return ""


_FRAGMENT_START_RE = re.compile(r"^(?:或|与|作为|当|对于|既往|在接受|经过|经充分|经铂|经含铂)")
_FRAGMENT_MID_RE = re.compile(r"无法|未充分|不能控制|药物")


def looks_like_short_fragment(short: str, full) -> bool:
    """简称是否为碎片；纯英文缩写（如 III期不可切NSCLC）不判碎片。"""
    s = strip_short_patient_tail(short)
    f = str(full or "").strip()
    if not s:
        return True
    if _FRAGMENT_START_RE.match(s) or _FRAGMENT_MID_RE.search(s):
        return True
    if re.search(r"(?:治疗|患者|联合|含|或|与|和|及)$", s):
        return True
    if not _ASCII_RE.search(s):
        if s == f and len(s) > 16:
            return True
        if len(s) > 20:
            return True
        if not _DISEASE_TAIL_RE.search(s) and _DISEASE_TAIL_RE.search(f):
            return True
    return False


_APPROVAL_DATE_RE = re.compile(r"^(\d{4})[-年./](\d{1,2})[-月./](\d{1,2})日?$")


def extract_approval_dates(pdf_bytes: bytes) -> list[dict]:
    """从申报材料里那张「新增适应症/功能主治… | 获批时间」表抽 (内容, 日期)。

    PDF 抽出来通常是这样的行序：
        1
        本品适用于…早期乳腺癌…
        2025-05-13
    """
    try:
        text = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_bytes, filetype="pdf"))
        text = _normalize_compat(text)
    except Exception:  # noqa: BLE001
        return []
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    out: list[dict] = []
    for index, line in enumerate(lines):
        match = _APPROVAL_DATE_RE.match(line)
        if not match:
            continue
        year, month, day = match.group(1), int(match.group(2)), int(match.group(3))
        if not (1 <= month <= 12 and 1 <= day <= 31):
            continue
        parts: list[str] = []
        cursor = index - 1
        while cursor >= 0 and len(parts) < 8:
            prev = lines[cursor]
            if _APPROVAL_DATE_RE.match(prev) or re.fullmatch(r"\d{1,3}", prev) or "获批时间" in prev:
                break
            parts.insert(0, prev)
            cursor -= 1
        content = re.sub(r"\s+", "", "".join(parts))
        if len(content) >= 8:
            out.append({"content": content, "date": f"{year}-{month:02d}-{day:02d}"})
    return out


def extract_indications_from_pdf(pdf_bytes: bytes) -> list[dict]:
    try:
        text = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_bytes, filetype="pdf"))
        text = _normalize_compat(text)
        m = re.search(
            r"说明书全部适应症(?:/功能主治)?\s*(.*?)(?:现行医保目录|说明书用法用量|所治疗疾病|药品申报条件|申报条件)",
            text,
            re.S,
        )
        if not m:
            return []
        block = m.group(1)
        # 申报条件常被 PDF 排版插在适应症中间（甚至跨页），只删这几句编号条件，
        # 不能用 (?=【|$) 一路吞到结尾，否则会把下一页的适应症续行一起删掉
        block = _strip_declaration_conditions(block)
        block = re.sub(r"\s+", "", block)
        return [
            {"indication_short": _short(piece), "indication_full": piece,
             "approval_country": "中国", "_from_pdf": True}
            for part in _split_numbered(block)
            for labeled in _split_by_disease_label(part)
            for sub in _split_product_sentences(labeled)
            for piece in _split_slash_names(_split_long_labeled_part(sub))
            if _is_indication_piece(piece) and _short(piece) and is_complete_indication_text(piece)
        ]
    except Exception:
        return []


# ================= 标准说明书（厂家官网 PDF）=================
_MANUAL_INDICATION_LABELS = ("适应症", "适应证", "功能主治")
_MANUAL_HEADING_RE = re.compile(r"【\s*[^】]{2,14}\s*】")


def _manual_pdf_text(pdf_bytes: bytes) -> str:
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        text = "\n".join(page.get_text() for page in doc)
        doc.close()
        # 页眉页脚会插进正文中间（「第2页/共12页」），先清掉
        text = re.sub(r"第\s*\d+\s*页\s*/\s*共\s*\d+\s*页", "", text)
        return _normalize_compat(text)
    except Exception:  # noqa: BLE001
        return ""


def _manual_section(text: str, labels) -> str:
    """取【适应症】/【用法用量】这一节，到下一个【章节】为止。"""
    for label in labels:
        match = re.search(rf"【\s*{label}\s*】([\s\S]*?)(?=【\s*[^】]{{2,14}}\s*】|$)", str(text or ""))
        if match and match.group(1).strip():
            return match.group(1)
    return ""


_MANUAL_TITLE_RE = re.compile(r"^([\u4e00-\u9fa5A-Za-z0-9（）()、·\-]{2,20})[：:]$")
_MANUAL_BARE_TITLE_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9（）()、·\-+≥<>＜＞\s]{2,30}$")
_MANUAL_TITLE_ANCHORS = ("本品", "适用", "用于", "联合")
_MANUAL_BULLETS = ("●", "•", "·", "▪", "-")
_MANUAL_MANAGE_RE = re.compile(
    r"(?:使用|在开始使用|开始使用|服用).{0,80}?(?:时|前)?[，,]?\s*(?:应|需|要)?\s*(?:考虑|注意)"
    r"|(?:以下|如下)(?:几点|要点|注意事项)"
)
_MANUAL_NOISE_RE = re.compile(
    r"^(?:第?\s*\d+\s*页?\s*/?\s*共?\s*\d*\s*页?|\d+\s*/\s*\d+|核准日期|修改日期|"
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日.*)$"
)


def _is_manual_title(line: str) -> bool:
    """「转移性乳腺癌：」这种独占一行的病名标题（不能是「本品适用于…：」）。"""
    match = _MANUAL_TITLE_RE.match(line)
    if match:
        text = match.group(1)
        if any(anchor in text for anchor in _MANUAL_TITLE_ANCHORS):
            return False
        return not re.search(r"[。；]", text)
    # 有些说明书标题不带冒号，只是独占一行的病名（如「HIV-1 感染」「慢性乙型肝炎」）。
    text = str(line or "").strip()
    if not text or not _MANUAL_BARE_TITLE_RE.fullmatch(text):
        return False
    if re.search(r"[。；;：:，,]", text):
        return False
    if any(anchor in text for anchor in _MANUAL_TITLE_ANCHORS):
        return False
    return bool(_looks_like_disease_name(re.sub(r"\s+", "", text)))


def _legacy_manual_split(block: str) -> list[dict]:
    """没有「病名：」标题时退回老的拆法（编号 / 病名标签 / 本品句 / 斜杠）。"""
    text = re.sub(r"\s+", "", str(block or ""))
    out: list[dict] = []
    for part in _split_numbered(text) or [text]:
        for labeled in _split_by_disease_label(part):
            for sub in _split_product_sentences(labeled):
                for piece in _split_slash_names(_split_long_labeled_part(sub)):
                    if not (_is_indication_piece(piece) and _short(piece)):
                        continue
                    record = {"indication_short": _short(piece), "indication_full": piece,
                              "_from_manual": True, "_manual_title": ""}
                    if record not in out:
                        out.append(record)
    return out


def extract_indications_from_manual_pdf(pdf_bytes: bytes) -> list[dict]:
    """从标准说明书（厂家官网 PDF）取【适应症】。

    结构规则（按真实说明书排的）：
    - 「病名：」独占一行 = 一条适应症；
    - 标题下的正文（含 ● 方案列表）属于这一条；● **各自再成一条**；
    - 整段没有标题时（单段说明），整段算一条；
    - 返回的 indication_full **不带**「病名：」前缀（前缀信息放在 _manual_title）。
    """
    block = _manual_section(_manual_pdf_text(pdf_bytes), _MANUAL_INDICATION_LABELS)
    if not block:
        return []

    items: list[dict] = []
    target: dict | None = None
    for raw in str(block).splitlines():
        line = raw.strip()
        if not line or _MANUAL_NOISE_RE.match(line):
            continue
        if _is_manual_title(line):
            items.append({
                "title": re.sub(r"\s+", "", line.rstrip("：:")),
                "lead": "", "bullets": [],
            })
            target = {"item": items[-1], "bullet": None}
            continue
        if items and line in _MANUAL_BULLETS:
            items[-1]["bullets"].append("")
            target = {"item": items[-1], "bullet": len(items[-1]["bullets"]) - 1}
            continue
        if items and line[0] in _MANUAL_BULLETS and len(line) > 1:
            items[-1]["bullets"].append(line[1:].strip())
            target = {"item": items[-1], "bullet": len(items[-1]["bullets"]) - 1}
            continue
        if not items:
            items.append({"title": "", "lead": "", "bullets": []})
            target = {"item": items[-1], "bullet": None}
        if target is None:
            continue
        if target["bullet"] is None:
            target["item"]["lead"] += line
        else:
            target["item"]["bullets"][target["bullet"]] += line

    out: list[dict] = []
    for item in items:
        title = str(item["title"] or "").strip()
        lead = str(item["lead"] or "").strip()
        bullets = [b.strip() for b in item["bullets"] if b.strip()]
        if _MANUAL_MANAGE_RE.search(lead):
            lead = _MANUAL_MANAGE_RE.split(lead, maxsplit=1)[0].strip()
            bullets = []
        texts = bullets if bullets else ([lead] if lead else [])
        for text in texts:
            if not (_is_indication_piece(text) or _looks_like_disease_name(title)):
                continue
            short = title or _short(text)
            if not short:
                continue
            record = {"indication_short": short, "indication_full": text,
                      "_from_manual": True, "_manual_title": title}
            if record not in out:
                out.append(record)
    if not any(item["title"] for item in items):
        # 一段到底、没有「病名：」标题的说明书：退回编号/句读拆分
        return _legacy_manual_split("".join(item["lead"] for item in items))
    return out


def extract_dosage_from_manual_pdf(pdf_bytes: bytes, max_len: int = 400) -> str:
    """【用法用量】首段（去掉换行，截断到 max_len）。"""
    block = _manual_section(_manual_pdf_text(pdf_bytes), ("用法用量",))
    if not block:
        return ""
    clean = re.sub(r"\s+", "", block)
    return clean[:max_len]
