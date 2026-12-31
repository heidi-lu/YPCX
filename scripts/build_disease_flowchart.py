# -*- coding: utf-8 -*-
"""生成 YPCX 疾病检索与疾病库流程图：SVG / HTML / PNG。"""
from __future__ import annotations

import html
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
OUT.mkdir(parents=True, exist_ok=True)
W, H = 1680, 4300
parts: list[str] = []


def add(value: str) -> None:
    parts.append(value)


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def rect(x, y, w, h, fill="#ffffff", stroke="#cbd5e1", rx=14, sw=1.6, dash=None):
    dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
    add(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" '
        f'stroke="{stroke}" stroke-width="{sw}"{dash_attr}/>')


def text(x, y, value, size=20, fill="#1f2937", weight=400, anchor="middle"):
    add(f'<text x="{x}" y="{y}" font-size="{size}" fill="{fill}" font-weight="{weight}" '
        f'text-anchor="{anchor}">{esc(value)}</text>')


def lines(x, y, items, size=15.5, fill="#1f2937", gap=25, anchor="start", weight=400):
    for index, value in enumerate(items):
        text(x, y + index * gap, value, size=size, fill=fill, anchor=anchor, weight=weight)


def arrow(x1, y1, x2, y2, color="#64748b", sw=2.4):
    add(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{color}" '
        f'stroke-width="{sw}" marker-end="url(#arrow-{color[1:]})"/>')


def path(d, color="#64748b", sw=2.4, arrow_end=True):
    marker = f' marker-end="url(#arrow-{color[1:]})"' if arrow_end else ""
    add(f'<path d="{d}" fill="none" stroke="{color}" stroke-width="{sw}"{marker}/>')


def card(x, y, w, h, title, items=(), *, fill="#ffffff", stroke="#cbd5e1",
         title_fill="#0f172a", item_fill="#334155", title_size=20, item_size=15.2,
         gap=24.5, title_y=33, first_item_y=67, pad=24):
    rect(x, y, w, h, fill=fill, stroke=stroke)
    text(x + pad, y + title_y, title, size=title_size, fill=title_fill, weight=700, anchor="start")
    lines(x + pad, y + first_item_y, items, size=item_size, fill=item_fill, gap=gap)


def section(x, y, w, h, title, sub="", *, fill="#ffffff", stroke="#93c5fd", band="#dbeafe"):
    rect(x, y, w, h, fill=fill, stroke=stroke, sw=1.8)
    add(f'<path d="M {x + 16} {y} L {x + w - 16} {y} Q {x + w} {y} {x + w} {y + 16} '
        f'L {x + w} {y + 52} L {x} {y + 52} L {x} {y + 16} Q {x} {y} {x + 16} {y} Z" '
        f'fill="{band}" stroke="{stroke}" stroke-width="1.6"/>')
    text(x + 26, y + 35, title, size=22, fill="#0f172a", weight=700, anchor="start")
    if sub:
        text(x + w - 22, y + 34, sub, size=14.5, fill="#475569", anchor="end")


def build_svg() -> str:
    colors = ["64748b", "2563eb", "16a34a", "d97706", "7c3aed"]
    add(f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">')
    add('<defs>')
    for color in colors:
        add(f'<marker id="arrow-{color}" viewBox="0 0 10 10" refX="9" refY="5" '
            f'markerWidth="8" markerHeight="8" orient="auto-start-reverse">'
            f'<path d="M 0 0 L 10 5 L 0 10 z" fill="#{color}"/></marker>')
    add('</defs>')
    add(f'<rect x="0" y="0" width="{W}" height="{H}" fill="#f8fafc"/>')

    # Header
    text(W / 2, 55, "YPCX 疾病检索与疾病库流程图", size=42, fill="#0f172a", weight=700)
    text(W / 2, 93, "2026-12-31 当前实现 · 精确查库 → 多源检索 → 分型总览 → 快照/图谱 → 人工更新",
         size=17.5, fill="#64748b")
    text(W / 2, 120, "来源直达 URL｜疾病分型一种独立体系只留一段总览 + 一张图谱｜刷新与历史分离", size=14.5, fill="#64748b")

    # Entry + exact lookup
    rect(600, 140, 480, 54, fill="#1e3a8a", stroke="#1e3a8a", rx=27)
    text(840, 174, "进入疾病信息页（登录用户）", size=20, fill="#ffffff", weight=700)
    arrow(840, 194, 840, 220)
    rect(470, 224, 740, 84, fill="#ffffff", stroke="#f59e0b", sw=2)
    text(840, 258, "先查库：GET /diseases/lookup?name=输入病名", size=21, weight=700, fill="#78350f")
    text(840, 288, "在库精确匹配：规范化后比病名 / 别名 / 英文缩写 / 疾病编码，不做模糊 OR",
         size=15, fill="#92400e")
    arrow(840, 308, 840, 335)

    # Decision diamond
    add('<path d="M 840 335 L 1150 405 L 840 475 L 530 405 Z" fill="#fffbeb" '
        'stroke="#f59e0b" stroke-width="2"/>')
    text(840, 400, "在库精确命中？", size=21, fill="#78350f", weight=700)
    text(840, 433, "命中即直达已保存资料，不调用在线检索", size=15, fill="#92400e")

    # Branches
    path("M 530 405 L 380 405 L 380 520", color="#16a34a")
    path("M 1150 405 L 1250 405 L 1250 520", color="#d97706")
    card(70, 520, 520, 188, "命中 → 在库直达（不再在线搜索）", [
        "GET /diseases/{id}：48 业务字段 + 展示快照",
        "与搜索结果共用同一套分组卡片、统计表和来源链接",
        "旧记录无快照：只用 48 字段简化展示，不报错",
        "要刷新资料：管理员在疾病库点「更新」",
    ], fill="#f0fdf4", stroke="#86efac", title_fill="#166534", item_fill="#166534",
       item_size=14.6, gap=25, title_size=19.5)
    card(920, 520, 650, 98, "未命中 → 进入在线疾病检索", [
        "POST /diseases/search → run_disease_search(name)",
    ], fill="#fffbeb", stroke="#fbbf24", title_fill="#78350f", item_fill="#92400e",
       title_size=19.5, first_item_y=61, item_size=14.8)
    arrow(1250, 618, 1250, 750, color="#d97706")
    # In-library branch routes outside the search panel, then joins the common detail view.
    path("M 330 708 L 330 730 L 46 730 L 46 2125 L 118 2125", color="#16a34a", sw=2.6)
    text(470, 724, "命中直接看库内资料", size=13.5, fill="#15803d", anchor="start", weight=600)

    # B. Online retrieval
    section(100, 750, 1480, 1140, "B · 在线疾病检索（只返回结果，不自动写疾病库）",
            "run_disease_search · 多源证据 + LLM 整理 + 确定性后处理", stroke="#93c5fd", band="#dbeafe")
    card(130, 835, 330, 178, "① 收录官方资料", [
        "内置指南 / 论文登记表",
        "按病名匹配标题或高频页",
        "摘录原文页并标记来源",
        "可选用户链接仍兼容 API",
    ], title_size=19.5, item_size=14.5, gap=25)
    card(485, 835, 345, 178, "② 药品申报 PDF（NHSA）", [
        "候选药须适应症/医保限制对症",
        "先读缓存，再按药名查原文",
        "最多 3 个不同药品",
        "仅取原文，不改写、不摘要",
    ], fill="#f0fdf4", stroke="#86efac", title_fill="#166534", item_fill="#166534",
       title_size=19.5, item_size=14.5, gap=25)
    card(855, 835, 330, 178, "③ 百科补充", [
        "百度百科 WAP / 医学百科",
        "仅辅助：科室 / 治疗周期 / 就诊频率",
        "不用于统计数字",
        "读取失败仅记 warning",
    ], title_size=19.5, item_size=14.5, gap=25)
    card(1210, 835, 340, 178, "④ DeepSeek 网页搜索", [
        "5 组固定 query，取摘要",
        "跨组轮取；最多 12 条来源",
        "去重、字符预算裁剪",
        "用量 scene=disease 单列",
    ], title_size=19.5, item_size=14.5, gap=25)
    for x in (295, 657, 1020, 1380):
        add(f'<line x1="{x}" y1="1013" x2="{x}" y2="1032" stroke="#64748b" stroke-width="2"/>')
    add('<line x1="295" y1="1032" x2="1380" y2="1032" stroke="#64748b" stroke-width="2"/>')
    arrow(840, 1032, 840, 1050)
    rect(180, 1052, 1320, 62, fill="#eff6ff", stroke="#2563eb", sw=1.8)
    text(840, 1090, "证据汇总并编号 S1…Sn · 总预算 MAX_TOTAL_CHARS=56,000 · PDF 专属原文另存 field_text，不受模型预算截断",
         size=17, fill="#1e40af", weight=700)
    arrow(840, 1114, 840, 1142)
    rect(190, 1145, 1300, 104, fill="#ede9fe", stroke="#8b5cf6", sw=1.8)
    text(840, 1180, "LLM 整理：deepseek-chat · stage=disease_search · JSON 模式",
         size=21, fill="#5b21b6", weight=700)
    text(840, 1210, "只依据给定来源 → 48 个业务字段 + field_sources + field_variants + epidemiology + used_sources",
         size=15.5, fill="#4c1d95")
    text(840, 1235, "无依据字段留空；禁止用模型自带知识补答案", size=14.5, fill="#6d28d9")
    arrow(840, 1249, 840, 1288, color="#7c3aed")

    # Deterministic post-processing
    rect(140, 1290, 1400, 596, fill="#ffffff", stroke="#c4b5fd", sw=1.8)
    add('<path d="M 156 1290 L 1524 1290 Q 1540 1290 1540 1306 L 1540 1342 L 140 1342 L 140 1306 Q 140 1290 156 1290 Z" '
        'fill="#f5f3ff" stroke="#c4b5fd" stroke-width="1.6"/>')
    text(166, 1325, "确定性后处理（模型输出不能直接入库）", size=21.5, fill="#4c1d95", weight=700, anchor="start")
    text(1518, 1324, "引用、编码、治疗药名补充、统计口径全部由系统校验", size=14.5, fill="#6d28d9", anchor="end")
    post = [
        (160, 1368, "来源引用与多版本", [
            "只保留有效 S 编号；逐字段校验引用",
            "一般字段：同文合并 / 异文写入 field_variants",
            "疾病分型：只留各独立体系总览，不保留来源版本",
            "统计冲突按来源/口径各占一行",
        ]),
        (616, 1368, "药品申报信息专属字段", [
            "按 drug_pdf 来源顺序填信息1/2/3",
            "直接取 field_text 原文，不改写摘要",
            "新版取「疾病基本情况」；旧版无栏目才全文",
            "300 字或 4395 字都完整保留，不截断",
        ]),
        (1072, 1368, "PDF 选药：适应症准入", [
            "先由已入库药品适应症/医保限制筛对症药",
            "不能因材料提到合并症就选药（如卒中→糖尿病）",
            "同药排序：栏目命中 > 提及次数 > 年份",
            "美泊利珠 EGPA 取 2022 原文，不盲目取最新",
        ]),
        (160, 1620, "疾病编码（确定性）", [
            "内置 34,708 条主要编码字典",
            "病名 / 缩写 / 别名 → 结构变体匹配",
            "模型完全不参与疾病编码生成",
            "无命中留空；多候选写入 warning",
        ]),
        (616, 1620, "治疗药品名称：药品表补充", [
            "模型结果之后，读本地已入库且未删除药品",
            "按查询名/结果名/别名匹配适应症文本",
            "只追加通用名，不覆盖已有治疗类别与药名",
            "按药品核心名去重；不伪造 S 编号引用",
        ]),
        (1072, 1620, "统计与返回值校验", [
            "人数/台数等统一数字与单位格式",
            "缺失统计年份补「未知」；口径缺补 PDF 名",
            "系统字段覆盖模型输出：ID/编码/审核等",
            "返回 warnings、filled_count、elapsed_ms、model",
        ]),
    ]
    for x, y, title, items in post:
        card(x, y, 430, 228, title, items, fill="#faf5ff", stroke="#d8b4fe",
             title_fill="#5b21b6", item_fill="#4c1d95", title_size=19.3,
             item_size=14.55, gap=28, first_item_y=70)
    arrow(840, 1886, 840, 1925, color="#7c3aed")

    # C. Result display
    section(120, 1925, 1440, 330, "C · 检索结果返回与展示（不自动保存）",
            "返回字段与来源元数据完整带给前端", stroke="#38bdf8", band="#e0f2fe")
    rect(160, 1995, 1360, 54, fill="#f0f9ff", stroke="#bae6fd", rx=10, sw=1.3)
    text(184, 2029, "返回：query · disease_name · fields(48) · field_sources · field_variants · epidemiology · code_match · "
                    "sources · warnings · filled_count · elapsed_ms · generated_at · model",
         size=14.4, fill="#0c4a6e", anchor="start", weight=600)
    card(160, 2068, 650, 160, "页面展示（搜索 / 在库查看共用）", [
        "Hero：疾病名称、英文缩写、大类、疾病简介与来源",
        "分组卡片：基本信息、药品申报、分型就诊、治疗、统计、备注",
        "疾病分型只显示体系总览；字段来源 / 变体直接跳原 URL",
        "底部参考来源：内置官方资料 / 药品申报PDF / 百科 / 网搜",
    ], fill="#f0f9ff", stroke="#7dd3fc", title_fill="#075985", item_fill="#0c4a6e",
       title_size=19.5, item_size=14.7, gap=26)
    card(840, 2068, 680, 160, "当前结果动作", [
        "在线结果仅前端内存；刷新即丢，未保存不写 diseases",
        "管理员可点「保存到疾病库」；所有登录用户可导出",
        "导出当前结果：POST /diseases/search/export → fields 单行",
        "在库命中走 GET /diseases/{id}，不会重新调用在线检索",
    ], fill="#f0f9ff", stroke="#7dd3fc", title_fill="#075985", item_fill="#0c4a6e",
       title_size=19.5, item_size=14.7, gap=26)
    arrow(840, 2255, 840, 2295)

    # D. Save snapshot
    rect(180, 2298, 1320, 160, fill="#f0fdf4", stroke="#4ade80", sw=1.9)
    text(840, 2336, "D · 保存到疾病库（管理员）", size=22, fill="#166534", weight=700)
    lines(840, 2372, [
        "POST /diseases：fields + display_snapshot 一次提交；生成 D#### 疾病ID；默认审核状态待审核",
        "写 diseases 的 48 个业务字段 + disease_display_snapshots 展示快照（来源/变体/统计多行/URL/模型等）",
        "旧数据没有快照可读但只能简化展示；重新保存或更新后才有完整来源链接与多行统计",
    ], size=15.4, fill="#166534", gap=27.5, anchor="middle")
    arrow(840, 2458, 840, 2485, color="#16a34a")

    # E. Library + update
    section(100, 2490, 1480, 800, "E · 疾病库管理、查看与更新",
            "48 列浏览 · 多选导出 · 管理员维护", stroke="#a78bfa", band="#ede9fe")
    card(140, 2565, 660, 228, "疾病库列表与多选导出（不设批量入库/删除）", [
        "GET /diseases?q=&category=&review_status=&limit=&offset=",
        "48 列固定宽度；疾病名称列下方显示更新标注",
        "复选框仅用于选中导出：有勾选时按钮显示「导出选中 Excel/CSV」",
        "POST /diseases/export-selected {ids,format} → 只含勾选行",
        "未勾选：GET /diseases/export → 当前筛选的全部疾病",
    ], fill="#faf5ff", stroke="#d8b4fe", title_fill="#5b21b6", item_fill="#4c1d95",
       title_size=19.2, item_size=14.6, gap=29, first_item_y=66)
    card(830, 2565, 720, 228, "查看 / 删除 / 导入导出", [
        "查看：GET /diseases/{id} → 与搜索页共用结果渲染",
        "响应含 48 字段 + display_snapshot + refreshed_at",
        "旧记录无快照 → 简化展示，来源区可为空但不报错",
        "删除：DELETE /diseases/{id}，同时删对应展示快照",
        "管理员：导入 xlsx/csv 与下载模板；普通用户只读、可导出",
    ], fill="#faf5ff", stroke="#d8b4fe", title_fill="#5b21b6", item_fill="#4c1d95",
       title_size=19.2, item_size=14.6, gap=29, first_item_y=66)
    rect(170, 2822, 1340, 170, fill="#fff7ed", stroke="#fb923c", sw=1.9)
    text(840, 2858, "管理员「更新」：重新在线检索并原位刷新这条疾病", size=22, fill="#9a3412", weight=700)
    lines(840, 2893, [
        "确认 → POST /diseases/{id}/refresh → run_disease_search(原疾病名称)",
        "覆盖检索生成的字段；保留原「审核状态」和「备注」；写 updated_time / updated_by",
        "写入或替换展示快照，refreshed_at=本次时间 → 列表与详情标注「YYYY年M月D日更新此条信息」",
    ], size=15.4, fill="#9a3412", gap=27.5, anchor="middle")
    card(170, 3008, 1340, 226, "数据边界与兼容", [
        "展示快照独立成表；48 个业务字段与导出列不变，快照只用于还原来源 / 版本 / 统计多行",
        "在线检索 / 导出当前结果不写库；只有保存或更新才写数据库",
        "所有外部资料必须保留来源 URL；资料无依据的字段留空，不编造",
        "普通用户：搜索、查看、导出；管理员：保存、更新、删除、导入及账号管理",
    ], fill="#faf5ff", stroke="#c4b5fd", title_fill="#5b21b6", item_fill="#4c1d95",
       title_size=19.2, item_size=14.7, gap=29, first_item_y=68)

    # F. Subtype overviews and atlas generation
    section(100, 3320, 1480, 800, "F · 疾病分型总览与疾病图谱",
            "2026-12-31 新增：一种独立分型体系 = 一个体系总览 + 一张图谱", stroke="#f0abfc", band="#fae8ff")
    card(140, 3410, 700, 220, "疾病分型输出规则（disease_search.py）", [
        "只输出各独立分型体系的综合总览，不保留来源原版本",
        "同体系的细化版 / 简化版 / 分支 / 再分型并入所属总览",
        "仅一个体系：fields[疾病分型]；多个独立体系：field_variants + overview=true",
        "如卵巢癌只留 1 段总览；乳腺癌病理、分子为 2 个独立体系",
    ], fill="#fdf4ff", stroke="#d8b4fe", title_fill="#6b21a8", item_fill="#581c87",
       title_size=19.2, item_size=14.5, gap=27, first_item_y=68)
    card(880, 3410, 660, 220, "图谱入口与范围（disease.html）", [
        "每个分型体系总览对应 1 个疾病图谱入口",
        "整体总览 → overview 全病种；各体系总览 → 该体系范围",
        "不再为来源细化版 / 简化版单独出图谱",
        "弹窗提示：需截图给 AI 修正，发现错误请反馈",
    ], fill="#fdf4ff", stroke="#d8b4fe", title_fill="#6b21a8", item_fill="#581c87",
       title_size=19.2, item_size=14.5, gap=27, first_item_y=68)
    card(140, 3660, 700, 260, "两阶段生成（disease_atlas.py · think 模型）", [
        "第一步：依据权威知识生成完整分类树（ATLAS_ALGORITHM_VERSION=5）",
        "第二步：重读原始来源校准结构，仅标注原文可核对的占比",
        "树状图层层向下展开；同一实体只出现一次",
        "‘XX进一步分型’并入已有实体节点下（如 TNBC），不另起平行分支",
        "总览模式看全病种；体系变体只展开草稿/标题规定范围",
    ], fill="#fdf4ff", stroke="#d8b4fe", title_fill="#6b21a8", item_fill="#581c87",
       title_size=19.2, item_size=14.3, gap=26, first_item_y=68)
    card(880, 3660, 660, 260, "图谱记录、编辑与反馈", [
        "自动结果存 snapshot.atlas_records，可按体系重复打开",
        "下载可编辑 xlsx；人工修改 xlsx 只保存 manual 副本，不覆盖自动版",
        "节点名称、来源、占比与备注均保留来源追溯",
        "图谱弹窗显示模型与生成时间，并提示把问题截图反馈给 AI 修正",
    ], fill="#fdf4ff", stroke="#d8b4fe", title_fill="#6b21a8", item_fill="#581c87",
       title_size=19.2, item_size=14.3, gap=27, first_item_y=68)

    # Footer
    text(W / 2, 4170, "依据：disease_routes.py · disease_search.py · disease_atlas.py · disease_terms.py · disease_codes.py · disease.html · schema 48 字段",
         size=14.2, fill="#64748b")
    text(W / 2, 4198, "生成脚本：scripts/build_disease_flowchart.py · 由同一份代码逻辑输出 SVG / HTML / PNG",
         size=13.5, fill="#94a3b8")
    add("</svg>")
    return "\n".join(parts)


def main() -> None:
    svg = build_svg()
    stem = "YPCX疾病检索与疾病库流程图"
    svg_path = OUT / f"{stem}.svg"
    html_path = OUT / f"{stem}.html"
    png_path = OUT / f"{stem}.png"
    svg_path.write_text(svg, encoding="utf-8")
    html_doc = (
        "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        f"<title>{stem}</title><style>html,body{{margin:0;padding:0;background:#f8fafc;overflow:hidden}}"
        "svg{display:block}</style></head><body>"
        f"{svg}</body></html>"
    )
    html_path.write_text(html_doc, encoding="utf-8")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": W, "height": H}, device_scale_factor=1.5)
        page.set_content(html_doc, wait_until="load")
        page.wait_for_timeout(400)
        page.screenshot(path=str(png_path), full_page=True)
        browser.close()
    print("written:", svg_path, html_path, png_path, sep="\n")


if __name__ == "__main__":
    main()
