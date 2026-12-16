"""US-09.4 报告导出：PDF、PNG 图片摘要、只读 HTML 分享页。

所有函数只依赖报告 payload（纯 dict），不接触数据库和请求上下文，
便于单测直接调用。PDF 用 ReportLab 的 STSong-Light CID 字体支持中文；
PNG 摘要用 Pillow 绘制，避免浏览器截图依赖。
"""
from __future__ import annotations

import html
import io
from typing import Any

_CJK_FONT = "STSong-Light"


def _font() -> str:
    """注册中文字体（幂等），返回字体名。"""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    if _CJK_FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont(_CJK_FONT))
    return _CJK_FONT


def _safe(value: Any, default: str = "—") -> str:
    if value is None or value == "":
        return default
    return str(value)


def _assertion_evidence(assertion: dict[str, Any]) -> str:
    message = _safe(assertion.get("message"))
    if not assertion.get("header"):
        return message
    actual = assertion.get("actual")
    actual_text = " | ".join(str(value) for value in actual) if isinstance(actual, list) else _safe(actual, "未返回")
    expected = assertion.get("expected")
    return f"{message}，预期 {_safe(expected, '存在')}，实际 {actual_text}"

def _summary_rows(payload: dict[str, Any]) -> list[tuple[str, str]]:
    data = payload.get("data") or {}
    snapshot = data.get("snapshot") or {}
    coverage = data.get("coverage") or {}
    line_coverage = coverage.get("lineCoverage")
    coverage_text = (
        f"{line_coverage}% ({coverage.get('coveredLines', 0)}/{coverage.get('totalLines', 0)})"
        if line_coverage is not None else "未采集"
    )
    executed_interfaces = {
        (item.get("method"), item.get("path"))
        for item in data.get("results") or []
        if item.get("method") and item.get("path") and item.get("status") in {"passed", "assertion_failed"}
    }
    return [
        ("任务状态", _safe(data.get("status"))),
        ("通过率", _safe(data.get("passRateText"))),
        ("行覆盖率", coverage_text),
        ("用例总数", str(data.get("totalCount", 0))),
        ("已执行", str(data.get("executedCount", 0))),
        ("已判定接口", str(len(executed_interfaces)) if executed_interfaces else "—"),
        ("通过", str(data.get("passedCount", 0))),
        ("断言失败", str(data.get("assertionFailedCount", 0))),
        ("执行错误", str(data.get("executionErrorCount", 0))),
        ("跳过", str(data.get("skippedCount", 0))),
        ("被测环境", _safe(snapshot.get("baseUrl"))),
        ("环境标签", _safe(snapshot.get("envLabel"))),
        ("AI 研判状态", _safe(payload.get("aiStatus"))),
        ("研判模型", _safe(data.get("aiModel"))),
        ("生成时间", _safe(payload.get("createdAt"))),
    ]


def render_pdf(payload: dict[str, Any]) -> bytes:
    """生成 PDF 报告（A4，中文），返回字节。"""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import CondPageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font = _font()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        title="ZhiTest 数据报告",
        author="智测 ZhiTest",
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
    )
    title_style = ParagraphStyle("title", fontName=font, fontSize=18, leading=24, spaceAfter=10)
    h2_style = ParagraphStyle("h2", fontName=font, fontSize=12, leading=18, spaceBefore=12, spaceAfter=6)
    body_style = ParagraphStyle("body", fontName=font, fontSize=9, leading=14, wordWrap="CJK")

    data = payload.get("data") or {}
    story: list[Any] = []
    story.append(Paragraph("智测 ZhiTest · 接口测试报告", title_style))
    story.append(Paragraph(f"运行 ID：{html.escape(_safe(payload.get('runId')))}", body_style))
    if data.get("abortReason"):
        story.append(Paragraph(f"终止原因：{html.escape(_safe(data.get('abortReason')))}", body_style))
    story.append(Paragraph("一、范围与执行摘要", h2_style))
    story.append(Paragraph("依据本次运行选中的用例版本及其断言。通过率按可判定结果计算，代码覆盖率单独统计。", body_style))

    rows = [[Paragraph(html.escape(value), body_style) for value in row] for row in _summary_rows(payload)]
    table = Table(rows, colWidths=[38 * mm, 130 * mm])
    table.setStyle(
        TableStyle(
            [
                ("FONTNAME", (0, 0), (-1, -1), font),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("BACKGROUND", (0, 0), (0, -1), colors.HexColor("#F2F5FA")),
                ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#C9D2E0")),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    story.append(table)

    story.append(Paragraph("二、用例明细与执行证据", h2_style))
    results = data.get("results") or []
    if not results:
        story.append(Paragraph("（无执行结果）", body_style))
    for index, item in enumerate(results, start=1):
        request = item.get("request") or {}
        line = (
            f"{index}. {_safe(item.get('name'))} · {_safe(request.get('method') or item.get('method'))} "
            f"{_safe(request.get('url') or item.get('path'))} "
            f"· 状态 {_safe(item.get('status'))} · HTTP {_safe(item.get('responseStatus'))}"
        )
        story.append(Paragraph(html.escape(line), body_style))
        if item.get("scenario"):
            story.append(Paragraph(html.escape(f"用例场景：{item['scenario']}"), body_style))
        assertions = item.get("assertionResults") or []
        for assertion in assertions:
            mark = "通过" if assertion.get("passed") else "失败"
            msg = _assertion_evidence(assertion)
            story.append(Paragraph(html.escape(f"    [{mark}] {msg}"), body_style))
        if item.get("errorMessage"):
            story.append(Paragraph(html.escape(f"    错误：{_safe(item.get('errorMessage'))}"), body_style))
        story.append(Spacer(1, 2))

    story.append(CondPageBreak(45 * mm))
    story.append(Paragraph("三、模型研判与复测建议", h2_style))
    for line in _safe(payload.get("aiMessage")).splitlines():
        if line.strip():
            story.append(Paragraph(html.escape(line.strip()), body_style))
    story.append(Paragraph("四、范围限制", h2_style))
    story.append(Paragraph("结论仅适用于本次执行的用例、环境和断言。候选问题需结合证据人工复核。", body_style))

    def footer(canvas, document):
        canvas.setFont(font, 8)
        canvas.setFillColor(colors.HexColor("#6B7789"))
        canvas.drawRightString(A4[0] - 18 * mm, 9 * mm, f"智测 ZhiTest · 第 {document.page} 页")

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def render_png(payload: dict[str, Any]) -> bytes:
    """生成 PNG 图片摘要（一页报告卡片），返回字节。"""
    from PIL import Image, ImageDraw, ImageFont

    result_count = min(12, len((payload.get("data") or {}).get("results") or []))
    width, height = 1000, 695 + 20 * result_count
    image = Image.new("RGB", (width, height), "#FFFFFF")
    draw = ImageDraw.Draw(image)

    def font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
        for path in (
            "C:/Windows/Fonts/msyh.ttc",
            "C:/Windows/Fonts/simsun.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        ):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
        return ImageFont.load_default()

    title_f = font(30)
    h2_f = font(19)
    body_f = font(16)
    small_f = font(13)

    draw.rectangle([0, 0, width, 76], fill="#1F3A5F")
    draw.text((28, 22), "智测 ZhiTest · 数据报告", font=title_f, fill="#FFFFFF")

    data = payload.get("data") or {}
    y = 96
    draw.text((28, y), f"运行 ID：{_safe(payload.get('runId'))}", font=small_f, fill="#5B6B80")
    y += 26
    draw.text((28, y), f"通过率：{_safe(data.get('passRateText'))}", font=h2_f, fill="#1F3A5F")
    y += 40

    # 指标卡片
    cards = [
        ("用例总数", data.get("totalCount", 0), "#4C78A8"),
        ("通过", data.get("passedCount", 0), "#2E9E5B"),
        ("断言失败", data.get("assertionFailedCount", 0), "#D64545"),
        ("执行错误", data.get("executionErrorCount", 0), "#E08A1E"),
        ("跳过", data.get("skippedCount", 0), "#8A8F98"),
    ]
    card_w, gap = 176, 16
    x = 28
    for label, value, color in cards:
        draw.rounded_rectangle([x, y, x + card_w, y + 86], radius=8, fill=color)
        draw.text((x + 14, y + 12), label, font=small_f, fill="#FFFFFF")
        draw.text((x + 14, y + 40), str(value), font=font(30), fill="#FFFFFF")
        x += card_w + gap
    y += 104

    draw.text((28, y), "概要", font=h2_f, fill="#1F3A5F")
    y += 30
    for key, value in _summary_rows(payload):
        draw.text((30, y), f"{key}：{value}", font=body_f, fill="#2C3542")
        y += 25

    y += 8
    draw.text((28, y), "逐条结果", font=h2_f, fill="#1F3A5F")
    y += 28
    for item in (data.get("results") or [])[:12]:
        request = item.get("request") or {}
        line = f"{_safe(request.get('method'))} {_safe(request.get('url'))} · {_safe(item.get('status'))}"
        draw.text((30, y), line[:110], font=small_f, fill="#455268")
        y += 20
        if y > height - 40:
            break

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def render_html(payload: dict[str, Any], *, shared: bool = False) -> str:
    """生成自包含 HTML 报告，分享页额外显示链接说明。"""
    data = payload.get("data") or {}
    rows = "".join(
        f"<tr><th>{html.escape(k)}</th><td>{html.escape(v)}</td></tr>" for k, v in _summary_rows(payload)
    )
    results = data.get("results") or []
    items = []
    for item in results:
        request = item.get("request") or {}
        assertions = "；".join(
            f"{'通过' if a.get('passed') else '失败'} {_assertion_evidence(a)}"
            for a in (item.get("assertionResults") or [])
        )
        details = assertions
        if not shared and item.get("errorMessage"):
            details = " · ".join(part for part in (str(item["errorMessage"]), assertions) if part)
        items.append(
            "<li>"
            + html.escape(
                f"{_safe(request.get('method') or item.get('method'))} {_safe(request.get('url') or item.get('path'))} "
                f"· 状态 {_safe(item.get('status'))} · HTTP {_safe(item.get('responseStatus'))}"
            )
            + (f"<br><span class='muted'>{html.escape(details)}</span>" if details else "")
            + "</li>"
        )
    badge = "<span class='badge'>只读分享链接</span>" if shared else ""
    footer = (
        "<footer>该链接为只读分享，由报告生成方提供，无需登录即可查看；链接到期后自动失效。</footer>"
        if shared else ""
    )
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>智测 ZhiTest · 数据报告</title><style>"
        "body{font-family:system-ui,'Microsoft YaHei',sans-serif;margin:0;background:#F5F7FB;color:#1F2733;}"
        ".wrap{max-width:900px;margin:32px auto;padding:24px;background:#fff;border-radius:12px;"
        "box-shadow:0 2px 12px rgba(31,58,95,.08);}h1{font-size:22px;color:#1F3A5F;margin-top:0;}"
        ".badge{display:inline-block;background:#EAF2FF;color:#1F3A5F;border-radius:999px;padding:4px 12px;font-size:12px;}"
        "table{border-collapse:collapse;width:100%;margin:16px 0;}th,td{border:1px solid #DDE4EE;padding:8px 12px;text-align:left;font-size:14px;}"
        "th{background:#F2F5FA;width:160px;}ol{padding-left:22px;font-size:14px;line-height:1.6;}.muted{color:#6B7789;font-size:13px;}"
        "footer{margin-top:24px;color:#8A94A4;font-size:12px;}.analysis{white-space:pre-wrap;}"
        "</style></head><body><div class='wrap'>"
        "<h1>智测 ZhiTest · 数据报告</h1>"
        f"{badge}"
        f"<p>运行 ID：{html.escape(_safe(payload.get('runId')))}</p>"
        "<h2>范围与执行摘要</h2>"
        "<p>依据本次运行选中的用例版本及其断言。用例通过率与代码覆盖率分别统计。</p>"
        f"<table>{rows}</table><h2>模型研判与复测建议</h2>"
        f"<p class='analysis'>AI 研判：{html.escape(_safe(data.get('aiModel') or payload.get('aiStatus')))} — "
        f"{html.escape(_safe(payload.get('aiMessage')))}</p>"
        "<h2>用例明细与执行证据</h2>"
        f"<ol>{''.join(items) if items else '<li>无执行结果</li>'}</ol>"
        "<h2>范围限制</h2><p>结论仅适用于本次执行的用例、环境和断言。候选问题需结合证据人工复核。</p>"
        f"{footer}"
        "</div></body></html>"
    )
