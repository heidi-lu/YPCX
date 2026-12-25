import base64, json, re, logging, io
import pymupdf
from json_repair import repair_json
from pptx import Presentation
import llm_client
from config import VISION_MODEL

logger = logging.getLogger(__name__)


class VisionAccountError(RuntimeError):
    """视觉模型账户欠费/不可用；必须停止查询，不能走网搜兜底。"""
MAX_PAGES = 15
DPI = 150
MAX_B64_PER_IMAGE = 2_000_000

def _render_pdf_to_data_urls(pdf_bytes: bytes, pages: list[int] = None) -> list[str]:
    urls = []
    with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
        indices = pages if pages is not None else range(min(doc.page_count, MAX_PAGES))
        for idx in indices:
            if 0 <= idx < doc.page_count:
                pix = doc.load_page(idx).get_pixmap(matrix=pymupdf.Matrix(DPI/72, DPI/72), alpha=False, colorspace=pymupdf.csRGB)
                b64 = base64.standard_b64encode(pix.tobytes("png")).decode("ascii")
                if len(b64) <= MAX_B64_PER_IMAGE: urls.append(f"data:image/png;base64,{b64}")
    return urls

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)
def _clean_parse_json(raw: str) -> dict:
    text = _FENCE_RE.sub("", raw).strip()
    start, end = text.find("{"), text.rfind("}")
    try: return json.loads(text[start:end + 1])
    except: return json.loads(repair_json(text[start:end + 1]))

def _call_vlm(image_urls: list[str], prompt: str) -> str:
    content = [{"type": "image_url", "image_url": {"url": u}} for u in image_urls if u.startswith("data:image")]
    content.append({"type": "text", "text": prompt})
    try:
        result = llm_client.chat(
            [{"role": "user", "content": content}],
            model=VISION_MODEL,
            stage="vision",
            json_mode=False,
            temperature=0.0,
            max_tokens=4096,
            timeout=180,
            max_attempts=2,
            raise_on_error=True,
        )
    except Exception as e:
        detail = str(e)
        response = getattr(e, "response", None)
        if response is not None:
            detail += " " + getattr(response, "text", "")
        if "Arrearage" in detail or "overdue-payment" in detail or "欠费" in detail:
            raise VisionAccountError("视觉模型账户欠费，请充值后再查询") from e
        raise
    return result.text if result else ""

def _normalize_compat(text: str) -> str:
    import unicodedata
    out = []
    for ch in str(text or ""):
        code = ord(ch)
        if 0x2E80 <= code <= 0x2FDF or 0xF900 <= code <= 0xFAFF:
            out.append(unicodedata.normalize("NFKC", ch))
        else:
            out.append(ch)
    return "".join(out)


def _extract_pdf_key_info(pdf_bytes: bytes) -> dict:
    res = {}
    try:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
            full_text = _normalize_compat("\n".join([page.get_text() for page in doc]))
            idx = -1
            if "中国大陆首次上市时间" in full_text:
                idx = full_text.find("中国大陆首次上市时间") + len("中国大陆首次上市时间")
            elif "首次上市时间" in full_text:
                idx = full_text.find("首次上市时间") + len("首次上市时间")
                
            if idx != -1:
                snippet = full_text[idx:idx+30]
                m = re.search(r'(\d{4})\D{0,3}(\d{1,2})', snippet)
                if m: res["china_approval_date"] = f"{m.group(1)}-{int(m.group(2)):02d}"
            
            lines = full_text.split('\n')
            for i, line in enumerate(lines):
                if "药品名称" in line:
                    val = re.sub(r'.*?药品名称\s*[：:]\s*', '', line).strip()
                    if not val and i+1 < len(lines): val = lines[i+1].strip()
                    if val: res["cover_drug_name"] = re.sub(r'[_ \s]', '', val)
                    break
                        
            for i, line in enumerate(lines):
                if "企业名称" in line or "上市许可持有人" in line:
                    val = re.sub(r'.*?(?:企业名称|上市许可持有人)\s*[：:]\s*', '', line).strip()
                    val = re.sub(r"^[（(][^）)]*[）)]", "", val).strip()
                    j = i + 1
                    if not val and j < len(lines):
                        val = lines[j].strip()
                        j += 1
                    # 封面名称常被排版折行（“上海复宏瑞霖生物技术有 / 限公司”），继续拼接
                    while (val and j < len(lines)
                           and re.search(r"[\u4e00-\u9fa5]$", val)
                           and not re.search(r"(?:公司|集团|厂|中心|研究院|大学|医院)$", val)):
                        nxt = lines[j].strip()
                        if not nxt or not re.match(r"^[\u4e00-\u9fa5（）()]{2,15}$", nxt):
                            break
                        val += nxt
                        j += 1
                    if val: res["manufacturer"] = re.sub(r'[_ \s]', '', val)
                    break
            
            clean_text = re.sub(r'\s+', '', full_text)
            m_reg = re.search(r'(?:药品)?注册分类[：:]?([\u4e00-\u9fa5a-zA-Z0-9\.]+)', clean_text)
            if m_reg: res["registration_category"] = m_reg.group(1).strip()

            m_brand = re.search(r"(?:^|\n)商品名\s*[：:]?\s*\n?\s*([^\n]{1,20})", full_text)
            if m_brand:
                b = re.sub(r"[®™]", "", m_brand.group(1)).strip()
                b = re.split(r"通用名|商品名|规格|包装|药品", b)[0].strip()
                if 1 < len(b) <= 6 and re.search(r"[\u4e00-\u9fa5]", b):
                    res["brand_name"] = b

            m_launch = re.search(r"(?:该通用名)?全球首个上市国家/地区\s*\n?\s*([^\n]{1,30})", full_text)
            if m_launch:
                res["first_launch_country"] = m_launch.group(1).strip()
            m_no = re.search(r"注册证号/批准文号\s*\n?\s*([^\n]{1,60})", full_text)
            if m_no:
                res["approval_number"] = m_no.group(1).strip()

            # 参照药品（生物类似药的申报材料必填）：「利妥昔单抗（同原研美罗华）」
            # 「参照药品选择理由：原研利妥昔单抗（美罗华）」
            for pat in (
                r"参照药品名称[^（(]{0,20}[（(]同原研([\u4e00-\u9fa5]{2,10})[）)]",
                r"原研[\u4e00-\u9fa5]{0,15}[（(]([\u4e00-\u9fa5]{2,10})[）)]",
            ):
                m_ref = re.search(pat, clean_text)
                if m_ref:
                    res["reference_brand"] = m_ref.group(1).strip()
                    break
    except Exception as e:
        logger.warning(f"PDF 本地解析失败: {e}")
    return res

def _shape_texts(shapes):
    """递归取形状文本：普通文本框、组合形状里的文本框、表格单元格都要。"""
    for shape in shapes:
        try:
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    line = " | ".join(c for c in cells if c)
                    if line:
                        yield line
                continue
            if getattr(shape, "shape_type", None) == 6:  # MSO_SHAPE_TYPE.GROUP
                yield from _shape_texts(shape.shapes)
                continue
            if hasattr(shape, "text") and shape.text.strip():
                yield shape.text.strip()
        except Exception:
            continue


def _collect_ppt_text(ppt_bytes: bytes) -> str:
    text = ""
    if ppt_bytes.startswith(b'PK'):
        try:
            prs = Presentation(io.BytesIO(ppt_bytes))
            for slide in prs.slides:
                text += "\n".join(_shape_texts(slide.shapes)) + "\n"
            return text
        except Exception:
            pass
    if ppt_bytes.startswith(b'%PDF'):
        try:
            with pymupdf.open(stream=ppt_bytes, filetype="pdf") as doc:
                return "\n".join([page.get_text() for page in doc])
        except Exception:
            return ""
    try:
        prs = Presentation(io.BytesIO(ppt_bytes))
        for slide in prs.slides:
            text += "\n".join(_shape_texts(slide.shapes)) + "\n"
        return text
    except Exception:
        pass
    try:
        with pymupdf.open(stream=ppt_bytes, filetype="pdf") as doc:
            return "\n".join([page.get_text() for page in doc])
    except Exception:
        return ""


_REFERENCE_HINT = re.compile(r"参照药品|参比|对照药|阳性对照|原研|仿制")


def _extract_brand_from_text(clean_text: str) -> str:
    """从 PPT 文本里取商品名；跳过“参照药品：西妥昔单抗（爱必妥®）”这类对照药。"""
    raw_text = str(clean_text or "")
    text = re.sub(r"\s+", "", raw_text)
    # 1) 结构化写法：通用名/商品名 菲诺利单抗注射液/安佑平
    m = re.search(
        r"通用名\s*[/／]?\s*商品名\s*[：:]?\s*([^/／]{1,30}?)\s*[/／]\s*([^/／]{1,10}?)(?=英文名|注册规格|规格|商品名|通用名|$)",
        text,
    )
    if m:
        window = text[max(0, m.start() - 10):m.end() + 10]
        cand = m.group(2).strip(" ：:®™")
        if cand and 1 < len(cand) <= 8 and not _REFERENCE_HINT.search(window):
            return cand
    # 2) “商品名：X”——按原始行读取，不能把下一行公司名拼进商品名
    for m in re.finditer(r"商品名\s*[：:]?\s*([^\n\r；;，,。]{1,40})", raw_text):
        # “商品名：”本身就说明是本品；只防前面紧挨着“参照药品”的写法
        window = raw_text[max(0, m.start() - 10):m.start()]
        if _REFERENCE_HINT.search(window):
            continue
        # 同一行内品牌与厂家用空格分隔时，只取第一段
        cand = re.split(r"\s+", m.group(1).strip())[0]
        cand = re.sub(r"[®™]", "", cand)
        cand = re.split(r"通用名|商品名|规格|包装|英文名|注册|上市许可|生产企业|企业名称|持有人", cand)[0].strip()
        if 1 < len(cand) <= 8 and cand not in {"通用名", "商品名"}:
            return cand
    # 3) （X®）——跳过对照药上下文
    for m in re.finditer(r"[（(]([^）)]{1,10}?)[®™][）)]", text):
        window = text[max(0, m.start() - 40):m.end() + 20]
        if _REFERENCE_HINT.search(window):
            continue
        cand = m.group(1).strip()
        if 1 < len(cand) <= 8:
            return cand
    # 4) X®
    for m in re.finditer(r"([\u4e00-\u9fa5A-Za-z]{2,6})[®™]", text):
        window = text[max(0, m.start() - 40):m.end() + 20]
        if _REFERENCE_HINT.search(window):
            continue
        cand = m.group(1).strip()
        if cand not in {"通用名", "商品名"}:
            return cand
    return ""


PPT_GUIDE_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9（）()]{2,24})[：:]\s*《([^》]{4,60})》\s*([^。\n]{0,140})"
)


def _extract_ppt_guidelines_local(text: str) -> list[dict]:
    """从 PPT 文本里直读「病名：《指南名》推荐 级别」。

    PPT 里这张表格式很规整，正则比 LLM 可靠——LLM 会把「初治滤泡性淋巴瘤」
    抽成「滤泡性淋巴瘤」，把「初治/维持」这种关键限定丢掉。
    """
    out = []
    for m in PPT_GUIDE_RE.finditer(text):
        disease = m.group(1).strip(" 　-—·")
        name = m.group(2).strip()
        rec = m.group(3).strip(" ，,。；;")
        if len(disease) < 3 or not name:
            continue
        # 病名要像个病名，不能是「药品基本信息」这种栏目标题；
        # 「慢性淋巴细胞白血病（CLL）」这种带英文缩写的，先去掉括号再判
        core = re.sub(r"[（(][^）)]*[）)]$", "", disease)
        if not re.search(r"(癌|瘤|白血病|病|炎|综合征|哮喘|皮炎|感染|硬化|衰竭)$", core):
            continue
        if core in {"通用名", "商品名", "药品名称", "适应症"}:
            continue
        out.append({"indication_short": disease, "name": name, "recommendation": rec})
    return out


def _clean_ppt_guide_name(name: str) -> str:
    value = re.sub(r"\s+", " ", str(name or "")).strip(" 　;；,，。")
    # 去掉 PPT 里右上角的参考文献编号/星号，如“指南2”“（2025）1”“管理4*”。
    value = re.sub(r"(?<=[\u4e00-\u9fa5])\d+[*＊]?$", "", value)
    value = re.sub(r"(?<=[）)》])\d+[*＊]?$", "", value)
    return value.strip()


def _is_ppt_disease_heading(line: str) -> bool:
    text = str(line or "").strip()
    if not text or len(text) > 32 or text.startswith(("《", "#", "*", "·", "•")):
        return False
    if any(word in text for word in ("指南", "共识", "倡议", "学会", "协会", "杂志", "管理", "年版", "证据", "推荐")):
        return False
    if ":" in text or "：" in text:
        return False
    core = re.sub(r"[（(][^）)]*[）)]$", "", text).strip()
    return bool(re.search(r"(癌|瘤|白血病|病|炎|综合征|哮喘|感染)$", core))


def _extract_ppt_guidelines_slide(text: str) -> list[dict]:
    """解析多行排版的“权威指南推荐”幻灯片。

    这类 PPT 导出 PDF 后，病名、指南名和推荐被拆成多行，旧正则匹配不到。
    这里按分组识别，只取明确的指南/共识名称，不摘要、不改名。
    """
    raw = str(text or "")
    marker = raw.find("权威指南推荐")
    if marker < 0:
        return []
    window = raw[marker:]
    # 只解析这一页；下一页开始前 PDF 提取结果会出现空行。
    page_end = re.search(r"\n\s*\n", window)
    if page_end:
        window = window[:page_end.start()]
    lines = [line.strip() for line in window.splitlines() if line.strip()]
    out: list[dict] = []
    disease = ""
    entries: list[dict] = []

    def flush():
        nonlocal entries
        for item in entries:
            item["name"] = _clean_ppt_guide_name(item.get("name", ""))
            if item["name"] and disease:
                out.append({"indication_short": disease, "name": item["name"], "recommendation": ""})
        entries = []

    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if _is_ppt_disease_heading(line):
            flush()
            disease = line
            idx += 1
            continue
        if not disease:
            idx += 1
            continue
        # 接续“指南标题的年份行”或“机构名：下一行是指南名”的多行写法。
        if entries and re.fullmatch(r"[（(]\d{4}(?:年版)?[）)]\d*[*＊]?", line):
            entries[-1]["name"] = entries[-1]["name"] + line
            idx += 1
            continue
        if line.startswith("《"):
            combined = line
            while "》" not in combined and idx + 1 < len(lines):
                idx += 1
                combined += lines[idx]
            match = re.search(r"《([^》]+)》", combined)
            if match:
                entries.append({"name": match.group(1), "recommendation": ""})
            idx += 1
            continue
        if line.endswith(("：", ":")) and idx + 1 < len(lines):
            entries.append({"name": line + lines[idx + 1], "recommendation": ""})
            idx += 2
            continue
        if len(line) >= 4 and re.search(r"(指南|共识|倡议|规范|推荐意见|管理指南)", line):
            entries.append({"name": line, "recommendation": ""})
        idx += 1
    flush()
    return out


def _extract_ppt_info(ppt_bytes: bytes) -> dict:
    res = {}
    text = _collect_ppt_text(ppt_bytes)

    if not text.strip(): return {}
    text = _normalize_compat(text)

    clean_text = re.sub(r'\s+', '', text)
    # 注册分类以 PDF 为准，PPT 不再重复解析；指南只从 PPT 取。

    # 传入保留换行的原文：商品名和下一行公司名不能粘连
    brand = _extract_brand_from_text(text)
    if brand:
        res["brand_name"] = brand

    # PPT 首页的「拟申请调出医保适应症」不在说明书正文里（如奥拉帕利单药前列腺癌）
    planned_removed = []
    ppt_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for idx, line in enumerate(ppt_lines):
        if not ("拟申请调出" in line and "适应症" in line):
            continue
        body_parts = []
        after = re.sub(r"^.*?适应症\s*[：:]\s*", "", line).strip()
        if after:
            body_parts.append(after)
        for nxt in ppt_lines[idx + 1:]:
            if any(stop in nxt for stop in (
                "拟申请", "现行医保", "CN-", "药品基本信息", "通用名", "商品名", "注册规格",
            )):
                break
            body_parts.append(nxt)
            if len("".join(body_parts)) > 400:
                break
        body = "".join(body_parts).strip("。；; ")
        if body and body not in planned_removed:
            planned_removed.append(body)
        if len(planned_removed) >= 5:
            break
    if planned_removed:
        res["planned_removed_indications"] = planned_removed

    # 指南优先用本地正则（自带病名，格式规整），LLM 只作兜底
    local_guides = _extract_ppt_guidelines_local(text)
    if not local_guides:
        local_guides = _extract_ppt_guidelines_slide(text)
    if local_guides:
        res["guidelines"] = local_guides
        res["_guidelines_local"] = True

    # PPT 首页「药品基本信息」里有这几项，之前全被丢掉了
    m_spec = re.search(r"注册规格[：:]\s*([^\n【]{3,60})", text)
    if m_spec:
        res["specification"] = re.sub(r"\s+", "", m_spec.group(1))[:100]
    # 注意：申报材料里的「中国大陆首次上市时间」是**通用名**层面的（利妥昔单抗=2000年4月），
    # 生物类似药不能直接用它当自己的上市时间
    m_first = re.search(r"(?:中国大陆)?首次上市时间[：:]\s*((?:19|20)\d{2})\s*年\s*(\d{1,2})?", clean_text)
    if m_first:
        res["generic_first_listing"] = f"{m_first.group(1)}-{int(m_first.group(2) or 1):02d}"
    m_ref = re.search(r"参照药品(?:建议)?[：:]\s*([\u4e00-\u9fa5A-Za-z]{2,20})", clean_text)
    if m_ref:
        res["reference_brand"] = re.sub(r"[®™]", "", m_ref.group(1)).strip()

    try:
        prompt = f"""请仔细阅读以下 PPT 原文（含表格内容），提取两类信息，严格输出 JSON：
        {{"indication_approval_times": [{{"indication_short": "纯病名", "approval_date": "YYYY-MM"}}],
          "guidelines": [{{"indication_short": "纯病名", "name": "指南/专家共识全名", "recommendation": "推荐内容摘要", "level": "证据或推荐级别"}}]}}
        【死命令】：
        1. 病名只保留纯病名，绝对不能带“拟新增”三个字。
        2. 指南只提取原文明确出现的指南名和推荐内容，不要编造；同一条指南的多个推荐合并成一条。
        3. 找不到的字段返回空列表 []。
        原文：{text[:24000]}"""
        result = llm_client.chat(
            [{"role": "user", "content": prompt}],
            stage="ppt",
            json_mode=True,
            timeout=120,
        )
        if not result:
            return res
        res_json = _clean_parse_json(result.text)
        if res_json.get("indication_approval_times"):
            res["indication_approval_times"] = res_json["indication_approval_times"]
        if res_json.get("guidelines") and not res.get("_guidelines_local"):
            res["guidelines"] = res_json["guidelines"][:30]
    except Exception as e:
        logger.warning(f"PPT 大模型抽取失败: {e}")
    return res

def _extract_body_info(pdf_bytes: bytes) -> dict:
    try:
        urls = _render_pdf_to_data_urls(pdf_bytes)
        if not urls: return {}
        prompt = """提取正文信息。严格输出JSON：
        {"dosage_form":"", "specification":"", "indications":[{
            "indication_short":"极简疾病名", "indication_full":"完整原话", 
            "dosage_full":"用法用量"
        }]} 
        【死命令】：1. 遇到分号必须拆分。2. 不要输出获批时间；说明书正文通常没有分适应症获批日期，由 PPT/官方公告另行解析。3. 不要从 PDF 提取指南，指南只从 PPT 取。4. 找不到的字段填 ""。"""
        resp = _call_vlm(urls, prompt)
        return _clean_parse_json(resp)
    except VisionAccountError:
        raise
    except: return {}

def _extract_new_indication_dates(pdf_bytes: bytes) -> list[dict]:
    """从「新增适应症或功能主治」表里抽（适应症文本, 获批时间）。

    申报材料里这张表最常见的形式是：
        非霍奇金淋巴瘤：初治滤泡性淋巴瘤患者…  | 2020-09-30 | 维持治疗：…
        慢性淋巴细胞白血病：与氟达拉滨…      | 2020-09-30 | 利妥昔单抗和FC…
    PDF 抽出来是线性的，所以按「日期前面的那段文字」来配。
    """
    out: list[dict] = []
    try:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
            text = _normalize_compat("\n".join(page.get_text() for page in doc))
        # 表头是「新增适应症或功能主治 / 获批时间 / 用法用量」三连，正文按行排：
        #   适应症文本 → 日期 → 用法用量 → 下一行适应症文本…
        m = re.search(
            r"新增适应症或功能主治[\s\S]{0,100}?获批时间[\s\S]{0,100}?用法用量([\s\S]*?)"
            r"(?:参照药品名称|现行医保目录|说明书全部适应症|说明书用法用量)",
            text,
        )
        if not m:
            return out
        block = m.group(1)
        prev = 0
        for dm in re.finditer(r"((?:19|20)\d{2})-(\d{1,2})-(\d{1,2})", block):
            chunk = re.sub(r"\s+", "", block[prev: dm.start()])
            prev = dm.end()
            # 同一块里若混进了上一行的「用法用量」，取最后一个句号之后的部分
            head = re.split(r"[。；]", chunk)[-1]
            head = head[-120:]
            if len(head) < 6:
                continue
            # 老 PDF 的「风」常是康熙部首 ⻛，统一成正常字，否则和适应症名匹配不上
            try:
                from indication_regex import _RADICAL_OVERRIDE
                head = "".join(_RADICAL_OVERRIDE.get(ch, ch) for ch in head)
            except Exception:  # noqa: BLE001
                pass
            out.append({
                "text": head,
                "date": f"{dm.group(1)}-{int(dm.group(2)):02d}",
            })
    except Exception as e:  # noqa: BLE001
        logger.warning(f"新增适应症获批时间解析失败: {e}")
    return out


def extract_medical_pdf_vision(pdf_bytes: bytes | None, ppt_bytes: bytes | None = None) -> dict:
    res = {"cover_drug_name": "", "manufacturer": "", "registration_category": "", 
           "china_approval_date": "", "dosage_form": "", "specification": "", 
           "indications": [], "brand_name": "", "indication_approval_times": [], "guidelines": [],
           "planned_removed_indications": []}

    if pdf_bytes:
        res.update(_extract_pdf_key_info(pdf_bytes))
        body = _extract_body_info(pdf_bytes)
        if body:
            if body.get("dosage_form"): res["dosage_form"] = body["dosage_form"]
            if body.get("specification"): res["specification"] = body["specification"]
            if body.get("indications"):
                for ind in body["indications"]:
                    ind.pop("guidelines", None)
                res["indications"] = body["indications"]

    if ppt_bytes:
        ppt_res = _extract_ppt_info(ppt_bytes)
        if ppt_res.get("brand_name") and not res.get("brand_name"): res["brand_name"] = ppt_res["brand_name"]
        if ppt_res.get("specification") and not res.get("specification"): res["specification"] = ppt_res["specification"]
        if ppt_res.get("reference_brand") and not res.get("reference_brand"): res["reference_brand"] = ppt_res["reference_brand"]
        if ppt_res.get("generic_first_listing"): res["generic_first_listing"] = ppt_res["generic_first_listing"]
        if ppt_res.get("indication_approval_times"): res["indication_approval_times"] = ppt_res["indication_approval_times"]
        if ppt_res.get("guidelines"): res["guidelines"] = ppt_res["guidelines"]
        if ppt_res.get("planned_removed_indications"): res["planned_removed_indications"] = ppt_res["planned_removed_indications"]
    return res
