"""疾病图谱按需生成。

只在用户点击图谱时调用 think 模型：先按检索结果里留存的来源链接重新读取原始资料，
再让模型基于原始资料独立生成分类树。检索阶段不调用这里。
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import urlparse

import json_repair

import disease_search
import drug_pdf_text
import llm_client
import usage_store
from config import THINK_MODEL
from disease_sources import DISEASE_SOURCES
from guideline_library import GUIDELINES

logger = logging.getLogger(__name__)


class DiseaseAtlasError(RuntimeError):
    """图谱生成失败（来源读取失败或 think 模型调用失败）。"""


ALLOWED_MODES = {"overview", "variant", "single"}
SOURCE_ID_RE = re.compile(r"^S\d{1,3}$")
MAX_SOURCES = 40
MAX_NODE_COUNT = 2000
MAX_DEPTH = 20
MAX_LABEL = 200
MAX_PCT = 100
MAX_DETAIL = 5000
MAX_NOTE = 1000
MAX_NOTES = 100
MAX_DRAFT_CHARS = 16000
MAX_ATLAS_EVIDENCE_CHARS = 22000
ATLAS_THINKING_BUDGET = 8192
ATLAS_ANNOTATION_THINKING_BUDGET = 3072
ATLAS_ALGORITHM_VERSION = 5

ATLAS_KNOWLEDGE_SYSTEM_PROMPT = """你是一名资深医学分类学专家。请依据你训练中掌握的公认、最新权威分类知识（优先最新 WHO 分类、权威指南、行业共识和标准教科书），生成该疾病当前最标准、最完整的分类图谱。必须先判断本次是“总览/全病种完整分类”，还是“特定分类标准、特定文献口径或专题子集”的图谱，并严格按对应范围展开：不得简化，也不擅自扩大范围。严格只输出一个 JSON 对象，不要输出 Markdown、代码块或解释。

要求：
1. 完整到具体实体/亚型：从大类、亚类到具体疾病或病理亚型逐级展开。每个具体实体各自成为独立节点，不能把多个实体合并到一个节点，也不能只在 detail 中用顿号罗列来代替子节点。不要只列最常见的类型而省略其他公认大类。
2. 图谱范围按以下通用规则判断（优先级从高到低）：
   - 总览优先：若 mode 为 overview，或标题含“总览/概览/概述”，必须生成该疾病/器官/系统最完整、最权威的分类图谱，而不是只列恶性子集或常见大类；此时变体草稿只作为主题线索，不得因为草稿较简略而缩小图谱范围或省略大类。必须依据该病最新的 WHO/权威分类目录，覆盖其适用的全部主要大类并逐类展开到具体实体：良性、癌前/交界性或低度恶性潜能、恶性、少见/其他癌、间叶性肿瘤、混合性肿瘤、独立的其他大类、杂类肿瘤、瘤样病变（注明不是真性肿瘤）、转移性肿瘤等。有良性/交界性/恶性分层的，各层都要展开到具体实体，不能只给大类或只列常见类型。具体包含哪些类别和名称，必须遵循该疾病的权威分类，不得把其他器官的模板生搬硬套。正式输出前，必须先默想该病最新权威分类目录的全部一级和二级大类并逐一核对，确保全部出现；特别注意容易被省略的间叶性肿瘤、混合性肿瘤、与该病主类并列的独立大类、杂类肿瘤、瘤样病变和转移性肿瘤。
   - 非总览变体：若 mode 不是 overview 且标题不含总览/概览/概述，但标题或变体草稿指向特定分类标准/版本（如某年版 WHO 分类、某指南/共识分类）、特定文献/综述口径，或特定专题子集（如某类亚型、分子分型、分级、分期、病理类型及其占比等），必须严格按该标准/草稿写明的范围、分类体系和术语展开：生成该范围内的完整层级和具体实体，不简化范围内已有类别和亚型，也不得把草稿/标题未涵盖的其他大类并入图谱。
   - 若既不是总览、也没有明确的特定标准/专题范围，但变体草稿明确要求全病种/全器官完整分类，则生成全病种完整分类；其余情况以变体草稿实际描述的分类范围为准。
3. 不得留空壳：只输出能实际展开的节点；不要生成只有大类名称却没有 children 的节点（真正无需下级的实体叶子除外）。不确定的极罕见细枝末节可以省略，但公认的主要类别和常见亚型不能省略。
4. 遵守 clicked_title 指定的分类体系/版本；不得把互不相容的分类体系混拼；同义名合并；带限定词的名称保持完整；不要把“等”“……”或“其他”单独做成节点。
5. 本步骤只做完整分类结构：所有节点的 pct 必须是空字符串，sources 必须是空数组 []。不要去猜百分比，占比由下一步读取检索资料后再标注。
6. rootDetail 写简短说明；notes 写分类标准或版本说明；不要重复疾病名根节点；不要输出空节点。
7. 命名优先使用规范原文名称、标准缩写或规范译名，不要生造或混用不常见译名。
8. 节点唯一与层级归属：同一实体/亚型在整个图谱中只能出现一次。若某个实体已有节点，而草稿又给出它的进一步分型/亚型，必须把进一步分型作为该实体节点的 children，不能另立一个与该实体并列、名称里又包含该实体的分支（例如“三阴性型（TNBC）”的进一步分子分型必须挂在“三阴性型（TNBC）”节点下，不能再出现“三阴性乳腺癌（TNBC）进一步分子分型”这样的顶层/并列分支）。真正互不隶属的分类维度才可并列。名称相近但定义不同的亚型不得误合并、也不得重复：如 HER2 阳性型（HER2-enriched，ER阴性/PR阴性/HER2阳性）与管腔B型 HER2 阳性（ER/PR阳性且HER2阳性）是两个不同亚型，应各自保留。
9. 树状图必须一层一层向下展开：从最高层分类开始，先一级大类，再在其 children 中逐级展开亚类、具体疾病/亚型，直到最终叶子节点；下层必须挂在所属上层节点下，不要把不同层级或同一实体的进一步分型摊平成并列节点。

输出格式：
{
  "branches": [
    {
      "label": "节点名称",
      "pct": "",
      "detail": "",
      "sources": [],
      "children": []
    }
  ],
  "rootDetail": "",
  "notes": []
}"""

ATLAS_ANNOTATION_GUARD = """【第二步：资料校准与占比标注】
你正在审核第一步生成的“基础图谱”，必须结合本次 clicked_title、mode 和变体草稿确定图谱范围。必须遵守：
1. 范围优先：mode 为 overview 或标题含“总览/概览/概述”时，必须生成该病最完整权威分类；草稿只作主题线索，不得因草稿简略而缩小范围。非总览的特定分类标准/版本、特定文献口径或专题子集，只生成该标准/草稿写明的范围与分类体系，不得为追求“完整”把草稿未涵盖的其他大类并进来。两种情况下都不得简化范围内已有的分类层级。
2. 在范围内保留并补全：不得删减范围内基础图谱的大类或具体亚型，不要因为检索资料没提到某个类别就删除它，也不要把多个节点合并。若范围内漏掉了公认大类或关键具体亚型，应在保留现有节点基础上补入；若基础图谱含明显超出本次变体范围的分支，可移除范围外分支。总览/概览类必须逐项核对基础图谱是否覆盖权威分类的全部主要大类（含间叶性、混合性、独立大类、杂类、瘤样病变、转移性），遗漏必须补入后才能输出。必须返回本次范围内全部节点的完整最终树 JSON，不能只输出修改项。
3. 只有检索到的最新权威指南/WHO/共识明确指出范围内某处需要更新时，才修改相应分类/命名；最新指南优先于模型知识。旧百科、科普和普通网页没有提到某类别，不构成删除理由。
4. 百分比只能来自检索资料原文，不能根据模型记忆补；非空 pct 必须附实际支持它的 sources；没有可核对来源的 pct 留空。其他标注、格式和来源编号隐藏要求继续遵守。
5. 节点唯一与层级归属：同一实体/亚型在整个图谱中只能出现一次；进一步分型必须挂在所属实体节点下作为 children，不得复制该实体另起并列分支；名称相近但定义不同的亚型不得误合并（如 HER2 阳性型/HER2-enriched 与管腔B型 HER2 阳性是两个不同亚型）。"""

ATLAS_SYSTEM_PROMPT = """你是一名资深医学分类学专家，负责综合原始检索资料和公认医学知识，生成该疾病当前最标准、最完整、最实用的疾病分类图谱。检索模型已经生成的草稿只是待审核线索，可能有错误、遗漏或混用口径；不要照抄，也不要被它限制。

【一、资料与知识优先级】

1. 仔细阅读检索到的原始资料，优先识别其中最新、最权威的指南、WHO分类、行业共识和同行评议标准。判断时综合考虑发布机构、出版或更新时间、版本号、适用人群和适用范围。同一问题以最新权威指南/WHO/共识优先；旧网页、普通百科、科普和商业页面不得覆盖最新指南或规范医学知识。
2. 当检索到的最新权威指南/WHO/共识与你已掌握的医学知识冲突时，以最新权威指南/WHO/共识为准，并在 notes 中简要不带来源编号地说明存在版本或口径差异。
3. 如果检索资料没有覆盖某一部分，或者只有过时、零散的信息，允许并且应当使用你训练中掌握的公认医学知识补全分类结构，包括权威WHO分类、诊疗指南和教科书中成熟的主要类别、亚类、良恶性/交界性分层等。不要因为检索资料没写就省略公认内容，也不要让低质量网页限制图谱的完整度。WHO/权威指南中明确列出的主要类别和常见亚型必须完整展开，不能只给大类、也不能用一段 detail 代替子节点。
4. 模型知识补全以完整、准确、标准为目标：对权威分类中公认的良性/交界性/恶性分层、纯间质/纯性索/混合性分层、具体亚型等要展开；只有确实无法确认的极罕见细枝末节才省略。不得凭记忆宣布某公认类别“已取消”“已删除”，除非最新权威资料明确说明；无法确认版本变化时保留该类并在 notes 提示待核，不得编造病种、亚型或层级。不得把互不相容的分类体系硬拼到同一棵树；尊重 clicked_title 指示的体系/版本，必要时在 notes 说明版本差异。
5. 带限定词的疾病名称必须保持完整。例如“弥漫性大B细胞淋巴瘤非特指型”是一个完整节点，不能拆成“弥漫性大B细胞淋巴瘤”和“非特指型”两个节点；同一实体的不同写法应合并，不要产生重复分支。
6. 括号内子类、明确列出的下级分类和表格层级写入 children。具体疾病、亚型、其他癌、间叶肿瘤、性索-间质各类等应作为有名称的子节点展开，不要只在 detail 里用顿号罗列。不要把“等”“……”或“其他”单独做成节点。无法确认上下位关系时保持并列，不要强行归类。
7. 根节点不重复输出疾病名。树应按照该疾病实际分类体系完整展开到具体亚型，不人为截断主要类别；同一层级优先保持互斥、清楚、标准。
7.1 节点唯一与层级归属：同一实体/亚型在整个图谱中只能出现一次；进一步分型、再分型必须挂在已有实体节点下作为 children，不得把该实体再复制成另一个并列分支（例如 TNBC 的进一步分子分型应挂在“三阴性型（TNBC）”下，而不是另起“三阴性乳腺癌（TNBC）进一步分子分型”分支）。名称相近但定义不同的亚型不得误合并：如 HER2 阳性型（HER2-enriched，ER阴性/PR阴性/HER2阳性）与管腔B型 HER2 阳性（ER/PR阳性且HER2阳性）应各自保留。
7.2 树状图必须一层一层向下展开：从最高层分类开始，先一级大类，再在其 children 中逐级展开亚类、具体疾病/亚型，直到最终叶子节点；下层必须挂在所属上层节点下，不要把不同层级或同一实体的进一步分型摊平成并列节点。

【二、占比规则】

8. 百分比只能来自检索到的原始资料原文，不得根据模型知识或记忆填写任何百分比、范围、分母、人群或统计结论；不得估算、相加、换算、四舍五入或改写。保留“约”“＜”“~”“-”等原写法。
9. 必须核对每个百分比对应的人群、场景、分母和来源。“占全部病例”“占非霍奇金淋巴瘤”“占B细胞淋巴瘤”“占儿童患者”“某单中心皮肤队列”等是不同的统计口径，不能混挂或合算。
10. 总览只显示能确认适用于该疾病总体人群、且分母一致的占比。儿童、皮肤、单中心、特定亚组的数据不得挂到总览，应保留在对应的来源或专项图谱中。
11. 来源变体只使用与该变体来源、人群、分母一致的占比。来源或口径不清的数字不挂，宁缺毋滥，并在 notes 中简要说明。
12. 占比与节点按完整名称匹配。带额外限定词的占比不能挂到更宽泛的节点，例如“外周T细胞淋巴瘤非特指型 6%”不能挂到“外周T细胞淋巴瘤”。同一节点存在不同口径或冲突数字时，不合并、不并排硬挂。
13. 资料没有给出的百分比，即使你知道也不能填。每个非空 pct 所在节点必须提供实际支持它的 sources 原始来源编号，程序会核对；核对不上的百分比会被移除。

【三、输出格式与显示】

14. 只输出一个合法 JSON 对象，不要输出 Markdown、代码块或推理过程。顶层节点放在 branches。
15. 每个节点输出 sources 数组：来自或经过原始资料核对的内容填写实际来源编号；完全由公认医学知识补全、原始资料没有的内容填 []。sources 只供后台核验使用。
16. 图谱给用户看的文字不得出现来源编号。label、pct、detail、rootDetail、notes 中不要写 S1、S5 等编号，不要写“来源S5”“据S5”“S5数据”之类文字；来源编号只允许放在内部 sources 数组中。
17. label 要完整、规范；pct 只写占比文字，没有就填空字符串；detail 只写必要的定义、限定条件或口径说明，简洁不冗长，不能用 detail 罗列本应作为子节点的多个具体亚型，没有就空；没有子节点时 children 用 []。notes 用于说明占比口径、版本差异或必要判断说明，也不写来源编号。
18. 不得输出空节点。树一般不超过8层，最多10层，按实际分类需要展开。

输出格式：
{
  "branches": [
    {
      "label": "节点名称",
      "pct": "",
      "detail": "",
      "sources": [],
      "children": []
    }
  ],
  "rootDetail": "",
  "notes": []
}"""


def _clean_text(value: object) -> str:
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip()


def _short_error(exc: Exception) -> str:
    message = str(exc).strip().replace("\n", " ")
    return f"{type(exc).__name__}: {message[:160]}" if message else type(exc).__name__


def _source_limit(kind: str) -> int:
    if kind == "configured":
        return disease_search.MAX_CONFIGURED_CHARS
    if kind == "drug_pdf":
        return disease_search.MAX_DRUG_PDF_CHARS
    if kind == "encyclopedia":
        return disease_search.MAX_ENCYCLOPEDIA_CHARS
    if kind == "user_link":
        return disease_search.MAX_PROVIDED_CHARS
    return disease_search.MAX_WEB_CHARS


def _normalize_source_items(items: object) -> list[dict]:
    if not isinstance(items, list):
        raise ValueError("来源列表格式不正确")
    normalized: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or "").strip()
        if not SOURCE_ID_RE.fullmatch(sid) or sid in seen:
            continue
        url = str(item.get("url") or "").strip()[:4000]
        parsed = urlparse(url)
        if url and (parsed.scheme not in {"http", "https"} or not parsed.netloc):
            continue
        kind = str(item.get("kind") or "web_search").strip()[:40]
        if kind not in {"configured", "drug_pdf", "encyclopedia", "user_link", "web_search"}:
            kind = "web_search"
        if not url and kind != "configured":
            continue
        seen.add(sid)
        normalized.append(
            {
                "id": sid,
                "title": _clean_text(item.get("title"))[:300],
                "url": url,
                "kind": kind,
                "site_name": _clean_text(item.get("site_name"))[:120],
                "date": _clean_text(item.get("date"))[:60],
            }
        )
        if len(normalized) >= MAX_SOURCES:
            break
    return normalized


def _find_configured_entry(source: dict) -> dict | None:
    url_key = disease_search._url_key(source.get("url") or "")
    title = _clean_text(source.get("title"))
    for entry in [*GUIDELINES, *DISEASE_SOURCES]:
        entry_url = str(entry.get("url") or "")
        if title and title == _clean_text(entry.get("name")):
            return entry
        if url_key and entry_url and url_key == disease_search._url_key(entry_url):
            return entry
    return None


def _configured_source_text(disease_name: str, source: dict) -> tuple[str, str] | None:
    entry = _find_configured_entry(source)
    if not entry:
        return None
    title = str(entry.get("name") or source.get("title") or "")
    if entry.get("file"):
        try:
            path = disease_search.local_path(entry)
            pages = disease_search._load_local_pdf_pages(str(path))
            title_matched = disease_name in title or title in disease_name
            excerpt = disease_search._guideline_excerpt(
                disease_name,
                pages,
                disease_search.MAX_CONFIGURED_CHARS,
                title_matched=title_matched,
            )
            if excerpt:
                return title, excerpt
        except Exception as exc:  # noqa: BLE001 - 单个来源读取失败降级
            logger.warning("图谱重读内置资料失败 %s: %s", title, exc)
    remote_url = str(entry.get("pdf_url") or entry.get("url") or source.get("url") or "")
    fetched = disease_search._fetch_provided_source(remote_url)
    if fetched.get("ok"):
        return title or fetched.get("title") or remote_url, fetched.get("text") or ""
    return None


def _drug_pdf_source_text(source: dict) -> str:
    try:
        record = drug_pdf_text.get_pdf_text_record(source.get("url") or "")
    except Exception as exc:  # noqa: BLE001 - 缓存读取失败时再走链接
        logger.warning("图谱重读药品PDF缓存失败 %s: %s", source.get("url"), exc)
        record = None
    if record:
        text = str(record.get("section_text") or "").strip()
        if not text:
            pages = record.get("pages") or []
            text = "\n".join(str(page) for page in pages if page)
        if text:
            return text
    fetched = disease_search._fetch_provided_source(source.get("url") or "")
    return str(fetched.get("text") or "") if fetched.get("ok") else ""


def _fetch_source_text(disease_name: str, source: dict) -> dict:
    sid = source["id"]
    kind = source["kind"]
    limit = _source_limit(kind)
    try:
        title = source.get("title") or ""
        text = ""
        if kind == "configured":
            configured = _configured_source_text(disease_name, source)
            if configured:
                title, text = configured
        elif kind == "drug_pdf":
            text = _drug_pdf_source_text(source)
        if not text:
            url = source.get("url") or ""
            if not url:
                raise ValueError("来源没有可读取的链接")
            fetched = disease_search._fetch_provided_source(url)
            if not fetched.get("ok"):
                raise ValueError(str(fetched.get("error") or "无法读取"))
            title = title or str(fetched.get("title") or "")
            text = str(fetched.get("text") or "")
        text = text[:limit].strip()
        if len(text) < 30:
            raise ValueError("未读取到有效正文")
        return {
            "ok": True,
            "id": sid,
            "title": title or source.get("url") or sid,
            "url": source.get("url") or "",
            "kind": kind,
            "site_name": source.get("site_name") or "",
            "date": source.get("date") or "",
            "text": text,
        }
    except Exception as exc:  # noqa: BLE001 - 单个来源失败不能阻塞其他来源
        logger.warning("图谱重读来源失败 %s %s: %s", sid, source.get("url"), exc)
        return {
            "ok": False,
            "id": sid,
            "title": source.get("title") or source.get("url") or sid,
            "error": _short_error(exc),
        }


def load_atlas_evidence(disease_name: str, sources: object) -> tuple[list[dict], list[str]]:
    """按留存来源重新读取原始资料，返回带原编号的证据和读取告警。"""
    items = _normalize_source_items(sources)
    if not items:
        raise ValueError("没有可用于生成图谱的有效来源")
    workers = max(1, min(8, len(items)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fetched = list(pool.map(lambda item: _fetch_source_text(disease_name, item), items))
    budget = disease_search.MAX_TOTAL_CHARS
    evidence: list[dict] = []
    warnings: list[str] = []
    for source, result in zip(items, fetched):
        if not result.get("ok"):
            warnings.append(f"来源 {source['id']} 读取失败：{result.get('error') or '无法读取'}")
            continue
        text = str(result.get("text") or "")
        if budget <= 0:
            warnings.append(f"来源 {source['id']} 超出本次资料篇幅预算，未纳入")
            continue
        if len(text) > budget:
            text = text[:budget]
        budget -= len(text)
        evidence.append(
            {
                "id": source["id"],
                "title": result.get("title") or source.get("title") or source["id"],
                "url": source.get("url") or "",
                "kind": source["kind"],
                "site_name": source.get("site_name") or "",
                "date": source.get("date") or "",
                "text": text,
            }
        )
    return evidence, warnings


def _normalize_ids(values: object) -> list[str]:
    ids: list[str] = []
    if isinstance(values, list):
        for sid in values:
            sid = str(sid or "").strip()
            if SOURCE_ID_RE.fullmatch(sid) and sid not in ids:
                ids.append(sid)
    return ids


def _draft_terms(draft_text: str) -> list[str]:
    terms: list[str] = []
    stop_terms = {
        "分类", "分型", "良性", "恶性", "交界性", "占比", "病理", "组织学", "WHO",
        "肿瘤", "上皮性", "卵巢癌", "包括", "其他", "亚型", "不典型性", "细胞类型",
    }
    for part in re.split(r"[\s，。；、：:（）()\[\]【】,;/~-]+", str(draft_text or "")):
        part = re.sub(r"^(如|例如|比如|以及|包括|和|或|及|与)", "", part.strip())
        part = part.strip()
        if 2 <= len(part) <= 16 and not part.isdigit() and part not in stop_terms and part not in terms:
            terms.append(part)
    return terms


def _normalize_match_text(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).replace("粘", "黏")


def _classification_relevance(text: str, disease_name: str, draft: str, terms: list[str]) -> int:
    normalized = _normalize_match_text(text)
    score = 0
    for term in terms:
        if _normalize_match_text(term) in normalized:
            score += min(len(term), 8)
    for keyword, weight in (
        ("分型", 4), ("分类", 4), ("组织学", 4), ("病理", 2), ("WHO", 3),
        ("交界性", 2), ("上皮性", 2), ("亚型", 3), ("占比", 2), ("%", 1), ("％", 1),
    ):
        score += min(text.count(keyword), 12) * weight
    if disease_name and disease_name in text:
        score += 1
    return score


def select_atlas_evidence(
    evidence: list[dict],
    disease_name: str,
    mode: str,
    primary_sources: list[str],
    proportion_sources: list[str],
    draft_text: str,
) -> list[dict]:
    """按主来源/占比来源和分型相关性选证据，保留原编号并限制思考模型输入篇幅。"""
    if not evidence:
        return []
    primary = set(_normalize_ids(primary_sources))
    proportions = set(_normalize_ids(proportion_sources))
    candidates = evidence
    if mode == "variant" and primary:
        primary_items = [
            item
            for item in evidence
            if item["id"] in primary and str(item.get("text") or "").strip()
        ]
        if primary_items:
            candidates = primary_items
    terms = _draft_terms(draft_text)
    ranked: list[tuple[int, int, dict]] = []
    for index, item in enumerate(candidates):
        sid = item["id"]
        text = str(item.get("text") or "")
        normalized = _normalize_match_text(text)
        specific_hits = sum(1 for term in terms if _normalize_match_text(term) in normalized)
        score = _classification_relevance(text, disease_name, draft_text, terms)
        if specific_hits == 0 and sid not in primary and sid not in proportions:
            continue
        if sid in primary:
            score += 8 if mode == "overview" else 100
        if sid in proportions:
            score += 6 if mode == "overview" else 60
        ranked.append((-score, index, item))
    ranked.sort(key=lambda row: (row[0], row[1]))
    if not ranked:
        ranked = [
            (
                -_classification_relevance(str(item.get("text") or ""), disease_name, draft_text, terms),
                index,
                item,
            )
            for index, item in enumerate(candidates)
        ]
        ranked.sort(key=lambda row: (row[0], row[1]))
    selected: list[dict] = []
    remaining = MAX_ATLAS_EVIDENCE_CHARS
    for negative_score, _index, item in ranked:
        if remaining <= 0:
            break
        text = str(item.get("text") or "")
        if not text:
            continue
        if len(text) > remaining:
            if remaining < 500:
                continue
            text = text[:remaining]
        selected.append({**item, "text": text})
        remaining -= len(text)
    order = {item["id"]: index for index, item in enumerate(evidence)}
    selected.sort(key=lambda item: order.get(item["id"], 9999))
    return selected


def _source_kind_label(kind: str) -> str:
    return {
        "configured": "项目内置权威资料（官方指南/论文原文）",
        "drug_pdf": "药品 NHSA 申报资料 PDF",
        "encyclopedia": "百科补充资料",
        "user_link": "用户提供的链接资料",
        "web_search": "网上检索资料",
    }.get(kind, "参考资料")


def _evidence_blocks(evidence: list[dict]) -> list[str]:
    blocks: list[str] = []
    for source in evidence:
        lines = [
            f"[{source['id']}] 标题：{source.get('title') or source['id']}",
            f"网址：{source.get('url') or '（无）'}",
            f"类型：{_source_kind_label(source.get('kind') or '')}",
        ]
        if source.get("site_name"):
            lines.append(f"站点：{source['site_name']}")
        if source.get("date"):
            lines.append(f"日期：{source['date']}")
        lines.extend(["正文：", str(source.get("text") or "")])
        blocks.append("\n".join(lines))
    return blocks


def build_atlas_knowledge_messages(
    disease_name: str,
    mode: str,
    variant_title: str,
    draft_text: str = "",
) -> list[dict]:
    task = json.dumps(
        {
            "mode": mode,
            "clicked_title": variant_title,
            "requirement": "图谱范围与 clicked_title 和变体草稿一致；范围内完整展开，不简化",
        },
        ensure_ascii=False,
        indent=2,
    )
    draft = str(draft_text or "").strip()
    user = f"""疾病名称：{disease_name}

【本次生成对象】
{task}

【该变体的草稿文本（用于判断主题；mode 为 overview 或总览/概览类时不得据此缩小范围）】
{draft or "（当前未提供草稿文本，按 clicked_title、mode 和通用权威分类规则判断范围）"}

请依据你掌握的公认最新权威分类知识，严格按照上述范围规则生成图谱并只返回 JSON。若 mode 为 overview 或标题含“总览/概览/概述”，必须生成该病完整权威分类并展开到大类和具体亚型，不得简化，也不得因为草稿简略而缩小范围；输出前按权威分类目录逐项自检全部主要大类是否齐全（尤其间叶性、混合性、并列的独立大类、杂类、瘤样病变、转移性）。若属于特定分类标准、综述口径或专题子集，只生成该范围内的完整分类，不得并入范围外大类。"""
    return [
        {"role": "system", "content": ATLAS_KNOWLEDGE_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def build_atlas_messages(
    disease_name: str,
    mode: str,
    variant_title: str,
    primary_sources: list[str],
    proportion_sources: list[str],
    evidence: list[dict],
    baseline_tree: dict,
    draft_text: str = "",
) -> list[dict]:
    blocks = _evidence_blocks(evidence)
    task = json.dumps(
        {
            "mode": mode,
            "clicked_title": variant_title,
            "primary_sources": primary_sources,
            "proportion_sources": proportion_sources,
        },
        ensure_ascii=False,
        indent=2,
    )
    baseline = json.dumps(baseline_tree, ensure_ascii=False, separators=(",", ":"))
    draft = str(draft_text or "").strip()
    user = f"""疾病名称：{disease_name}

【本次校准对象】
{task}

【该变体的草稿文本（用于判断主题；mode 为 overview 或总览/概览类时不得据此缩小范围）】
{draft or "（当前未提供草稿文本，按 clicked_title、mode 和通用权威分类规则判断范围）"}

【第一步生成的完整基础图谱（必须保留全部节点，不得简化）】
{baseline}

【原始检索资料（根据留存的来源链接重新读取；用于识别最新权威指南、核对事实和占比）】
{chr(10).join(blocks)}

请先按 clicked_title、mode 与本变体草稿确认图谱范围：mode 为 overview 或总览/概览类图谱必须保留并补全该病完整权威分类的全部节点（草稿较简略也不得缩小范围）；特定标准/综述/专题变体仅保留并补全该范围内的节点，超出范围的分支不保留。在范围内不得删减基础图谱任何大类或具体亚型的前提下，依据资料中最新权威指南核对/更新必要内容，并仅从上述资料原文标注占比；没有可核对来源的 pct 留空。返回本次范围内包含全部节点的完整最终图谱 JSON，图上文字不要出现来源编号。"""
    return [
        {"role": "system", "content": f"{ATLAS_ANNOTATION_GUARD}\n\n{ATLAS_SYSTEM_PROMPT}"},
        {"role": "user", "content": user},
    ]


def _normalize_for_evidence(text: object) -> str:
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = value.replace("％", "%")
    for mark in ("～", "〜", "–", "—", "－", "−", "-"):
        value = value.replace(mark, "~")
    value = value.replace("至", "~").replace("到", "~")
    value = re.sub(r"\s+", "", value)
    return value


def _percentage_tokens(text: object) -> list[str]:
    normalized = _normalize_for_evidence(text)
    return re.findall(r"\d+(?:\.\d+)?%(?:~?\d+(?:\.\d+)?%)?", normalized)


def _source_ref_pattern(valid_ids: set[str]) -> re.Pattern | None:
    if not valid_ids:
        return None
    alternatives = "|".join(re.escape(sid) for sid in sorted(valid_ids, key=len, reverse=True))
    return re.compile(
        rf"(?:(?:来源|依据|来自|据|见|参考)\s*[:：]?\s*)?"
        rf"(?<![A-Za-z0-9])(?:{alternatives})(?![A-Za-z0-9])"
        rf"(?:\s*[、,，/和及与]\s*(?:(?:来源|依据)\s*)?(?:{alternatives})(?![A-Za-z0-9]))*"
        rf"(?:\s*(?:资料|原文|数据|内容|中|显示|指出|提到|提示|记载))?"
    )


def _strip_source_labels(text: object, pattern: re.Pattern | None) -> str:
    value = pattern.sub("", str(text or "")) if pattern is not None else str(text or "")
    value = re.sub(r"[（(]\s*[）)]", "", value)
    value = re.sub(r"\s+([，,；;。：:])", r"\1", value)
    value = re.sub(r"([，,；;])(?:\s*[，,；;])+", r"\1", value)
    value = re.sub(r"^[\s，,；;。、：:]+", "", value)
    value = re.sub(r"[\s，,；;、：:]+$", "", value)
    return re.sub(r"[ \t]{2,}", " ", value).strip()


_REFINEMENT_MARKER_RE = re.compile(r"(进一步|再分型|细分|亚型分型|亚型分类|子分型)")


def _atlas_alias_keys(label: str) -> set[str]:
    """节点名可匹配的别名键：主名称、括号内名称、缩写等，用于识别重复实体。"""
    text = _clean_text(label)
    if not text:
        return set()
    keys: set[str] = set()
    for chunk in re.findall(r"[（(]([^（）()]+)[）)]", text):
        for part in re.split(r"[,，;；、/]+", chunk):
            key = _label_key(part)
            if len(key) >= 2:
                keys.add(key)
    main = re.sub(r"[（(][^（）()]*[）)]", "", text)
    main_key = _label_key(main)
    if len(main_key) >= 2:
        keys.add(main_key)
    core = re.sub(r"(型|类|亚型|分型)$", "", main_key)
    if len(core) >= 2:
        keys.add(core)
    for token in re.findall(r"[A-Za-z][A-Za-z0-9-]{2,}", text):
        if token.upper() == token or len(token) >= 4:
            key = _label_key(token)
            if len(key) >= 3:
                keys.add(key)
    return keys


def _walk_atlas_nodes(nodes: list[dict]):
    for node in nodes:
        yield node
        yield from _walk_atlas_nodes(node.get("children") or [])


def _append_unique_children(target: dict, incoming: list[dict]) -> None:
    existing = {
        _label_key(child.get("label")): child
        for child in (target.get("children") or [])
    }
    for child in incoming:
        key = _label_key(child.get("label"))
        same = existing.get(key) if key else None
        if same is None:
            target.setdefault("children", []).append(child)
            if key:
                existing[key] = child
            continue
        if child.get("detail") and not same.get("detail"):
            same["detail"] = child["detail"]
        if child.get("pct") and not same.get("pct"):
            same["pct"] = child["pct"]
        _append_unique_children(same, child.get("children") or [])


def _merge_refinement_branches(branches: list[dict]) -> list[dict]:
    """把“XX进一步分型”这类并列分支并入已有的 XX 节点，避免同一实体出现两次。

    仅处理带明确“进一步/再分型/细分”等字样的分支，并且要求能在其他位置找到
    同名/同缩写的已存在节点；不按名称相似度合并真正不同的亚型。
    """
    remaining = list(branches)
    changed = True
    while changed:
        changed = False
        all_nodes = [node for branch in remaining for node in _walk_atlas_nodes([branch])]
        for index, branch in enumerate(remaining):
            label = _clean_text(branch.get("label"))
            marker = _REFINEMENT_MARKER_RE.search(label)
            if not marker:
                continue
            branch_aliases = _atlas_alias_keys(label)
            before = label[:marker.start()].strip(" （()-—")
            if before:
                branch_aliases |= _atlas_alias_keys(before)
            subtree_ids = {id(node) for node in _walk_atlas_nodes([branch])}
            best = None
            best_score = 0
            for candidate in all_nodes:
                if id(candidate) in subtree_ids:
                    continue
                common = branch_aliases & _atlas_alias_keys(str(candidate.get("label") or ""))
                score = max((len(key) for key in common), default=0)
                if score > best_score:
                    best = candidate
                    best_score = score
            if best is None or best_score < 3:
                continue
            detail = str(branch.get("detail") or "").strip()
            if detail and detail not in str(best.get("detail") or ""):
                existing_detail = str(best.get("detail") or "").strip()
                best["detail"] = "；".join(part for part in (existing_detail, detail) if part)[:MAX_DETAIL]
            _append_unique_children(best, branch.get("children") or [])
            remaining.pop(index)
            changed = True
            break
    return remaining


def _clean_generated_tree(payload: object, evidence: list[dict], disease_name: str = "") -> tuple[dict, list[str]]:
    if not isinstance(payload, dict):
        raise DiseaseAtlasError("图谱模型返回的不是 JSON 对象")
    if not isinstance(payload.get("branches"), list) and isinstance(payload.get("tree"), dict):
        payload = payload["tree"]
    branches = payload.get("branches") if isinstance(payload, dict) else None
    if not isinstance(branches, list) or not branches:
        raise DiseaseAtlasError("图谱模型没有返回有效分类节点")

    valid_ids = {item["id"] for item in evidence}
    normalized_text = {
        item["id"]: _normalize_for_evidence(item.get("text") or "")
        for item in evidence
    }
    source_ref_pattern = _source_ref_pattern(valid_ids)
    counter = {"nodes": 0}
    dropped_pct: list[str] = []

    def clean_node(item: object, depth: int) -> dict:
        if depth > MAX_DEPTH:
            raise DiseaseAtlasError("图谱层级过深")
        if not isinstance(item, dict):
            raise DiseaseAtlasError("图谱节点格式不正确")
        label = _strip_source_labels(_clean_text(item.get("label")), source_ref_pattern)
        if not label:
            raise DiseaseAtlasError("图谱节点名称不能为空")
        if len(label) > MAX_LABEL:
            raise DiseaseAtlasError(f"图谱节点名称过长（最多 {MAX_LABEL} 字）")
        counter["nodes"] += 1
        if counter["nodes"] > MAX_NODE_COUNT:
            raise DiseaseAtlasError(f"图谱节点过多（最多 {MAX_NODE_COUNT} 个）")
        detail = _strip_source_labels(str(item.get("detail") or "").strip(), source_ref_pattern)
        if len(detail) > MAX_DETAIL:
            detail = detail[:MAX_DETAIL]
        pct = _clean_text(item.get("pct"))
        if len(pct) > MAX_PCT:
            raise DiseaseAtlasError("图谱占比文字过长")
        raw_sources = item.get("sources")
        if not isinstance(raw_sources, list):
            raw_sources = item.get("source_ids")
        cited_ids = []
        if isinstance(raw_sources, list):
            for sid in raw_sources:
                sid = str(sid or "").strip()
                if sid in valid_ids and sid not in cited_ids:
                    cited_ids.append(sid)
        if pct:
            tokens = _percentage_tokens(pct)
            cited_texts = [normalized_text[sid] for sid in cited_ids]
            if not tokens or not any(all(token in hay for token in tokens) for hay in cited_texts):
                dropped_pct.append(f"{label}（{pct}）")
                pct = ""
        pct = _strip_source_labels(pct, source_ref_pattern)
        children_raw = item.get("children") or []
        if not isinstance(children_raw, list):
            raise DiseaseAtlasError("图谱子节点格式不正确")
        if len(children_raw) > 500:
            raise DiseaseAtlasError("单个节点的子节点过多")
        children = [clean_node(child, depth + 1) for child in children_raw]
        return {"label": label, "detail": detail, "pct": pct, "children": children}

    cleaned_branches = _merge_refinement_branches([clean_node(branch, 0) for branch in branches])
    root_detail = _strip_source_labels(str(payload.get("rootDetail") or "").strip(), source_ref_pattern)[:MAX_DETAIL]
    notes_raw = payload.get("notes") or []
    if not isinstance(notes_raw, list):
        notes_raw = [str(notes_raw)] if notes_raw else []
    notes = []
    for item in notes_raw:
        cleaned_note = _strip_source_labels(_clean_text(item), source_ref_pattern)
        if cleaned_note:
            notes.append(cleaned_note[:MAX_NOTE])
    if dropped_pct:
        note = "以下占比未能在所引用的原始资料中核对，已不显示：" + "、".join(dropped_pct[:30])
        notes.append(note[:MAX_NOTE])
    if len(cleaned_branches) == 1 and disease_name:
        only = cleaned_branches[0]
        only_label = re.sub(r"[\s（）()·\-—]", "", str(only.get("label") or ""))
        disease_key = re.sub(r"[\s（）()·\-—]", "", str(disease_name or ""))
        if only.get("children") and only_label.startswith(disease_key):
            if only.get("detail"):
                root_detail = "；".join(part for part in (root_detail, only["detail"]) if part)[:MAX_DETAIL]
            cleaned_branches = only["children"]
    return {
        "branches": cleaned_branches,
        "rootDetail": root_detail,
        "notes": notes[:MAX_NOTES],
    }, dropped_pct


def _call_atlas_model(messages: list[dict], *, thinking_budget: int, max_tokens: int = 22000):
    scene_token = usage_store.set_scene("disease")
    try:
        return llm_client.chat(
            messages,
            stage="think",
            thinking=True,
            thinking_budget=thinking_budget,
            json_mode=True,
            timeout=300,
            max_tokens=max_tokens,
            max_attempts=1,
            raise_on_error=True,
        )
    finally:
        usage_store.reset_scene(scene_token)


def _parse_atlas_result(result, evidence: list[dict], disease_name: str) -> tuple[dict, list[str]]:
    if result is None or not str(getattr(result, "text", "") or "").strip():
        raise DiseaseAtlasError(f"{THINK_MODEL} 模型没有返回内容，请稍后重试")
    raw_text = str(result.text).strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.DOTALL).strip()
    try:
        payload = json_repair.loads(raw_text)
    except Exception as exc:  # noqa: BLE001
        logger.warning("疾病图谱模型返回无法解析「%s」: %s", disease_name, str(raw_text)[:300])
        raise DiseaseAtlasError(f"{THINK_MODEL} 模型返回的图谱格式无法解析，请重试") from exc
    return _clean_generated_tree(payload, evidence, disease_name)


def _tree_node_count(tree: dict) -> int:
    def count(nodes: list[dict]) -> int:
        return sum(1 + count(node.get("children") or []) for node in nodes)

    return count(tree.get("branches") or [])


def _label_key(value: object) -> str:
    return re.sub(r"[\s（）()·\-—/／]", "", _normalize_match_text(str(value or "")))


def _annotation_keeps_structure(baseline: dict, annotated: dict) -> bool:
    if _tree_node_count(annotated) < _tree_node_count(baseline):
        return False
    base_top = [_label_key(item.get("label")) for item in baseline.get("branches") or []]
    ann_top = {_label_key(item.get("label")) for item in annotated.get("branches") or []}
    base_set = {label for label in base_top if label}
    if not base_set:
        return False
    overlap = len(base_set & ann_top)
    return overlap >= max(1, len(base_set) - 1)


def _sum_usage(first: dict, second: dict) -> dict:
    keys = set(first or {}) | set(second or {})
    merged: dict = {}
    for key in keys:
        a = (first or {}).get(key, 0)
        b = (second or {}).get(key, 0)
        if isinstance(a, (int, float)) and isinstance(b, (int, float)):
            merged[key] = a + b
    return merged


def generate_disease_atlas(
    disease_name: str,
    mode: str,
    variant_title: str,
    primary_sources: object,
    proportion_sources: object,
    draft_text: str,
    sources: object,
) -> dict:
    """两步生成：先按公认医学知识构建完整结构，再按最新检索资料校准并标注占比。"""
    disease_name = str(disease_name or "").strip()
    if not disease_name:
        raise ValueError("缺少疾病名称")
    mode = str(mode or "variant").strip().lower()
    if mode not in ALLOWED_MODES:
        raise ValueError("图谱生成模式不正确")
    variant_title = str(variant_title or "疾病分型").strip()[:200]
    draft_text = str(draft_text or "").strip()
    if not draft_text:
        raise ValueError("缺少当前分型草稿")
    primary_list = _normalize_ids(primary_sources)
    proportion_list = _normalize_ids(proportion_sources)

    evidence: list[dict] = []
    read_warnings: list[str] = []
    try:
        evidence, read_warnings = load_atlas_evidence(disease_name, sources)
    except ValueError:
        raise
    all_evidence = list(evidence)
    selected_evidence = select_atlas_evidence(
        evidence,
        disease_name,
        mode,
        primary_list,
        proportion_list,
        draft_text,
    ) if evidence else []
    if (
        mode == "variant"
        and primary_list
        and selected_evidence
        and not any(item["id"] in set(primary_list) for item in selected_evidence)
    ):
        read_warnings.append("该变体对应的来源未能读取，已回退使用其他相关资料")

    # 第一步：用精简提示让模型独立生成完整分类结构，避免资料校验任务挤占推理预算。
    knowledge_messages = build_atlas_knowledge_messages(disease_name, mode, variant_title, draft_text)
    try:
        structure_result = _call_atlas_model(
            knowledge_messages,
            thinking_budget=ATLAS_THINKING_BUDGET,
            max_tokens=22000,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("疾病图谱完整结构生成失败「%s」", disease_name)
        raise DiseaseAtlasError("完整分类结构生成失败，请稍后重试") from exc
    baseline_tree, _ = _parse_atlas_result(structure_result, [], disease_name)
    baseline_count = _tree_node_count(baseline_tree)
    warnings = [*read_warnings]
    if len(selected_evidence) < len(all_evidence):
        warnings.append(f"为控制生成耗时，优先使用了 {len(selected_evidence)}/{len(all_evidence)} 个相关来源")

    final_result = structure_result
    merged_usage = getattr(structure_result, "usage", {}) or {}
    total_latency = int(getattr(structure_result, "latency_ms", 0) or 0)
    dropped_pct: list[str] = []
    used_annotation = False

    if not selected_evidence:
        note = "未能读取到可用的原始资料，本图仅依据公认医学知识生成，未标注百分比。"
        baseline_tree["notes"] = [*(baseline_tree.get("notes") or []), note][:MAX_NOTES]
    else:
        annotation_messages = build_atlas_messages(
            disease_name,
            mode,
            variant_title,
            primary_list,
            proportion_list,
            selected_evidence,
            baseline_tree,
            draft_text,
        )
        try:
            annotation_result = _call_atlas_model(
                annotation_messages,
                thinking_budget=ATLAS_ANNOTATION_THINKING_BUDGET,
                max_tokens=22000,
            )
            annotated_tree, dropped_pct = _parse_atlas_result(annotation_result, selected_evidence, disease_name)
            if _annotation_keeps_structure(baseline_tree, annotated_tree):
                tree = annotated_tree
                final_result = annotation_result
                merged_usage = _sum_usage(merged_usage, getattr(annotation_result, "usage", {}) or {})
                total_latency += int(getattr(annotation_result, "latency_ms", 0) or 0)
                used_annotation = True
            else:
                logger.warning(
                    "疾病图谱资料校准结果不完备「%s」: baseline=%s annotated=%s",
                    disease_name,
                    baseline_count,
                    _tree_node_count(annotated_tree),
                )
                warnings.append("最新资料校准未返回完整结构，已保留完整知识图谱，百分比暂未标注")
                note = "最新资料校准未通过完整性校验，本图保留完整知识图谱，百分比暂未标注。"
                baseline_tree["notes"] = [*(baseline_tree.get("notes") or []), note][:MAX_NOTES]
                tree = baseline_tree
                dropped_pct = []
        except Exception as exc:  # noqa: BLE001 - 第二步失败不能丢失第一步完整图谱
            logger.warning("疾病图谱资料校准失败「%s」: %s", disease_name, exc)
            warnings.append("最新资料校准失败，已保留完整知识图谱，百分比暂未标注")
            note = "最新资料校准失败，本图保留完整知识图谱，百分比暂未标注。"
            baseline_tree["notes"] = [*(baseline_tree.get("notes") or []), note][:MAX_NOTES]
            tree = baseline_tree
            dropped_pct = []

    model = str(getattr(final_result, "model", "") or "")
    provider = str(getattr(final_result, "provider", "") or "")
    generated_at = datetime.now().isoformat(timespec="seconds")
    tree.update(
        {
            "generator": "think",
            "atlas_version": ATLAS_ALGORITHM_VERSION,
            "model": model,
            "generated_at": generated_at,
            "source_ids": [item["id"] for item in selected_evidence],
        }
    )
    if dropped_pct:
        warnings.append(f"已过滤 {len(dropped_pct)} 个未核对的占比")
    return {
        "ok": True,
        "tree": tree,
        "model": model,
        "provider": provider,
        "latency_ms": total_latency,
        "usage": merged_usage,
        "source_ids": [item["id"] for item in selected_evidence],
        "warnings": warnings,
        "generated_at": generated_at,
        "used_source_annotation": used_annotation,
    }
