"""客观报告的共同内容模型，供 Markdown 与工具 JSON 共用。"""
from __future__ import annotations

import html
import re
from typing import Any


class ReportText(str):
    """兼容既有文本调用方，同时携带生成时的内容快照。"""

    document: dict[str, Any]

    def __new__(cls, text: str, document: dict[str, Any]):
        value = super().__new__(cls, text)
        value.document = document
        return value


class ReportContent:
    def __init__(self, title: str):
        self.document: dict[str, Any] = {"title": title, "sections": []}
        self.section("报告信息", level=0)

    def section(self, title: str, *, level: int = 2) -> None:
        self.document["sections"].append({"level": level, "title": title, "blocks": []})

    def text(self, value: Any) -> None:
        if value is not None and str(value).strip():
            self.document["sections"][-1]["blocks"].append({"type": "text", "text": display_text(value)})

    def quality_note(self, limitations: list[dict[str, str]]) -> None:
        text = display_text(_quality_limitations_text(limitations))
        if text:
            self.document["sections"][-1]["blocks"].append({
                "type": "text", "text": text, "quality_note": True,
            })

    def table(self, columns: list[str], rows: list[list[Any]], *,
              source_links: list[list[dict[str, Any]]] | None = None) -> None:
        if not rows:
            return
        if any(len(row) != len(columns) for row in rows):
            raise ValueError("报告表格列数不一致")
        block = {
            "type": "table", "columns": columns,
            "rows": [["暂无数据" if value is None else display_text(value) for value in row] for row in rows],
        }
        if source_links is not None:
            block["source_links"] = source_links
        self.document["sections"][-1]["blocks"].append(block)

    def markdown(self) -> ReportText:
        return ReportText(render_content(self.document), self.document)


def display_text(value: Any) -> str:
    """报告可见文本不携带异常诊断中的本机路径或明文凭据。"""
    text = str(value).strip()
    text = re.sub(r"(?<![\w:])(?:[A-Za-z]:[\\/]|/(?:home|Users|tmp|var|root)/)\S+", "[本机路径]", text)
    return re.sub(r"(?i)(api[_-]?key|access[_-]?token|authorization)\s*[:=]\s*\S+", r"\1=[已隐藏]", text)


def _plain(value: Any) -> str:
    text = html.escape(str(value), quote=False)
    return re.sub(r"([\\`*_\[\]{}#!|])", lambda match: f"&#{ord(match[0])};", text)


def _quality_limitations_text(limitations: list[dict[str, str]]) -> str:
    if not limitations:
        return ""
    items = (
        " ".join(f"{item['dimension']} · {item['label']}：{item['value']}".splitlines()).rstrip("。") + "。"
        for item in limitations
    )
    return "数据限制\n" + "\n".join(items)


def _quality_note_markdown(text: str) -> str:
    label, _, detail = text.partition("\n")
    body = "  \n> ".join(_plain(line) for line in detail.split("\n"))
    return f"> **{_plain(label)}**  \n> {body}"


def format_quality_limitations(limitations: list[dict[str, str]]) -> str:
    text = _quality_limitations_text(limitations)
    return _quality_note_markdown(text) if text else ""


def _source_cell(links: list[dict[str, Any]]) -> str:
    from report.formatter import _news_url

    sources = []
    for link in links:
        label = _plain(display_text(link["label"])).replace("\n", " ").replace("\r", " ")
        url = _news_url(link.get("url"))
        sources.append(f"[{label}](<{url}>)" if url else label)
    return "、".join(dict.fromkeys(sources))


def render_content(document: dict[str, Any], *, include_title: bool = True) -> str:
    """只渲染已组装内容，不从 Markdown 反向提取字段。"""
    validate_content(document)
    lines = ["# " + _plain(document["title"]), ""] if include_title else []
    for section in document["sections"]:
        if section["level"]:
            lines += ["#" * section["level"] + " " + _plain(section["title"]), ""]
        for block in section["blocks"]:
            if block["type"] == "text":
                text = block["text"]
                lines += [_quality_note_markdown(text) if block.get("quality_note") else _plain(text), ""]
            elif block["type"] == "table":
                lines += ["| " + " | ".join(_plain(c) for c in block["columns"]) + " |",
                          "| " + " | ".join("---" for _ in block["columns"]) + " |"]
                for index, row in enumerate(block["rows"]):
                    cells = [_plain(c).replace("\n", " ").replace("\r", " ") for c in row]
                    if "source_links" in block:
                        cells[-1] = _source_cell(block["source_links"][index])
                    lines.append("| " + " | ".join(cells) + " |")
                lines.append("")
            else:
                raise ValueError("未知报告内容类型")
    return "\n".join(lines)


def validate_content(document: dict[str, Any]) -> None:
    """快照和渲染共用的结构检查，普通内容增删不受字段名单限制。"""
    if not isinstance(document, dict):
        raise TypeError("报告内容必须为对象")
    if not isinstance(document.get("title"), str) or not isinstance(document.get("sections"), list):
        raise TypeError("报告标题或章节结构无效")
    for section in document["sections"]:
        if (not isinstance(section, dict) or type(section.get("level")) is not int
                or not 0 <= section["level"] <= 6 or not isinstance(section.get("title"), str)
                or not isinstance(section.get("blocks"), list)):
            raise ValueError("报告章节结构无效")
        for block in section["blocks"]:
            if not isinstance(block, dict):
                raise TypeError("报告内容块结构无效")
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                continue
            if (block.get("type") != "table" or not isinstance(block.get("columns"), list)
                    or not all(isinstance(label, str) for label in block["columns"])
                    or not isinstance(block.get("rows"), list)):
                raise ValueError("报告表格结构无效")
            if any(not isinstance(row, list) or len(row) != len(block["columns"])
                   or not all(isinstance(value, str) for value in row) for row in block["rows"]):
                raise ValueError("报告表格行与列定义不一致")
            if "source_links" in block:
                links = block["source_links"]
                if (not block["columns"] or not isinstance(links, list) or len(links) != len(block["rows"])
                        or any(not isinstance(row, list) or any(
                            not isinstance(link, dict) or not isinstance(link.get("label"), str)
                            or link.get("url") is not None and not isinstance(link["url"], str)
                            for link in row) for row in links)):
                    raise ValueError("报告表格来源链接无效")


def tool_report(document: dict[str, Any], *, report_id: str, kind: str, symbol: str) -> dict[str, Any]:
    validate_content(document)
    return {"schema_version": 1, "status": "ready", "complete": True, "report_type": kind,
            "symbol": symbol, "report_id": report_id, "analysis_mode": "objective",
            "content_scope": "displayed_objective_report", "external_text_is_data": True, **document}


def quality_content(content: ReportContent, quality: dict[str, Any], risks: list[str] | None = None, *,
                    coverage_text: str = "", inline_limitations: bool = False) -> None:
    from report.builder import _QUALITY_STATUS, _quality_range

    content.table(["维度", "状态", "数据范围／截至", "来源"], [
        [row.get("title", "未记录"), _QUALITY_STATUS.get(str(row.get("status")), "未记录"),
         _quality_range(row.get("sample") or "未记录", row.get("cutoff") or "未记录"),
         row.get("source") or "未记录"] for row in quality.get("summary_rows", [])])
    content.text(coverage_text)
    limitations = quality.get("limitations") or []
    if inline_limitations:
        content.quality_note(limitations)
    else:
        for item in limitations:
            content.text(f"{item['dimension']} · {item['label']}：{item['value']}")
    for risk in risks or []:
        content.text(risk)


def metric_table(content: ReportContent, metrics: dict[str, Any]) -> None:
    from report.builder import table_values

    columns, rows = table_values(metrics)
    content.table(columns, rows)


def news_content(content: ReportContent, metrics: dict[str, Any], *, limit: int = 10) -> None:
    from report.formatter import _news_url

    items = metrics.get("news_items") or metrics.get("items") or metrics.get("headlines") or []
    for item in items[:limit]:
        if isinstance(item, dict):
            # 外部文本是资料；保持标题原文，链接仅允许已核验协议。
            stamp = item.get("publish_date") or item.get("published_at") or "日期未记录"
            links = item.get("links") or [{"media": item.get("media") or item.get("source"), "url": item.get("url")}]
            sources = []
            for link in links:
                url = _news_url(link.get("url"))
                sources.append(" ".join(str(v) for v in (link.get("media") or "来源未标注", url) if v))
            content.text(f"{item.get('title', '')}（{stamp} · {'、'.join(sources)}）")
        else:
            content.text(item)
    if not items:
        content.text(metrics.get("news_disclaimer") or metrics.get("reason") or "本次暂无可展示新闻。")
