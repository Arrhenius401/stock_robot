// 轻量安全 Markdown 渲染：原始输入先整体转义，再识别受限的块级和行内语法。

function esc(s) {
  return String(s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function isSafeLink(url) {
  return /^(https?:\/\/|mailto:)/i.test(url) && !/["'`*<>]/.test(url);
}

function inline(s) {
  // 行内代码保留字面值，不能被后续链接或强调规则再次解析。
  return s.split(/(`[^`]+`)/g).map((part, index) => index % 2
    ? `<code>${part.slice(1, -1)}</code>`
    : part
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>")
    .replace(/\[([^\]]+)\]\((?:&lt;)?([^\s)]+?)(?:&gt;)?\)/g, (match, label, url) => (
      isSafeLink(url)
        ? `<a href="${url}" target="_blank" rel="noopener">${label}</a>`
        : label
    ))
    // 在语法识别后恢复正文实体，避免外部文本被当成 Markdown；代码保留字面值。
    .replace(/&amp;((?:#\d+|#x[0-9a-f]+|amp|lt|gt|quot|apos);)/gi, "&$1")
  ).join("");
}

export function splitTableNotes(value) {
  const digits = "⁰¹²³⁴⁵⁶⁷⁸⁹";
  const label = String(value ?? "");
  const match = label.match(/(?:[⁰¹²³⁴⁵⁶⁷⁸⁹]+[ˋ⸴、])+[⁰¹²³⁴⁵⁶⁷⁸⁹]+$/);
  if (!match) return null;
  const notes = match[0].replace(/[⁰¹²³⁴⁵⁶⁷⁸⁹ˋ⸴、]/g, char =>
    digits.includes(char) ? String(digits.indexOf(char)) : "、");
  return [label.slice(0, match.index), notes];
}

function inlineTableCell(value) {
  const suffix = splitTableNotes(value);
  return suffix ? inline(suffix[0]) + `<sup>${suffix[1]}</sup>` : inline(value);
}

export function newsTableColumns(headers) {
  const labels = headers.map(header => String(header).replace(/[⁰¹²³⁴⁵⁶⁷⁸⁹ˋ⸴、]+$/g, "").trim());
  if (![2, 3].includes(labels.length) || !labels.includes("标题") || !labels.includes("来源")) return null;
  const roles = {标题: "news-title", 来源: "news-source", 发布日期: "news-date", 发布时间: "news-date", 日期: "news-date"};
  return labels.every(label => Object.hasOwn(roles, label)) ? labels.map(label => roles[label]) : null;
}

function isUnorderedList(line) {
  return /^\s*[-*]\s+/.test(line);
}

function isOrderedList(line) {
  return /^\s*\d+\.\s+/.test(line);
}

function isQuote(line) {
  return /^\s*&gt;\s?/.test(line);
}

function isBlockStart(line) {
  return /^(#{1,4})\s/.test(line)
    || isUnorderedList(line)
    || isOrderedList(line)
    || isQuote(line)
    || line.trim().startsWith("```")
    || /^\s*\|/.test(line)
    || /^\s*(---+|\*\*\*+)\s*$/.test(line);
}

export function renderMarkdown(text) {
  // 把原文按受支持的 Markdown 块渲染。先转义输入，再生成本函数控制的 HTML。
  if (!text) return "";

  const lines = esc(String(text)).split("\n");
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (line.trim().startsWith("```")) {
      const buf = [];
      i += 1;
      while (i < lines.length && !lines[i].trim().startsWith("```")) {
        buf.push(lines[i]);
        i += 1;
      }
      out.push(`<pre><code>${buf.join("\n")}</code></pre>`);
      i += 1;
      continue;
    }

    const tableHead = line.match(/^\s*\|(.+)\|\s*$/);
    if (tableHead && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
      const headers = tableHead[1].split("|").map((header) => header.trim());
      const columns = newsTableColumns(headers);
      const cellClass = index => columns ? ` class="${columns[index]}"` : "";
      const rows = [];
      i += 2;
      while (i < lines.length) {
        const row = lines[i].match(/^\s*\|(.+)\|\s*$/);
        if (!row) break;
        rows.push(row[1].split("|").map((cell) => cell.trim()));
        i += 1;
      }
      const head = `<tr>${headers.map((header, index) => `<th${cellClass(index)}>${inlineTableCell(header)}</th>`).join("")}</tr>`;
      const body = rows
        .map((row) => `<tr>${row.map((cell, index) => `<td${cellClass(index)}>${index === 0 ? inlineTableCell(cell) : inline(cell)}</td>`).join("")}</tr>`)
        .join("");
      out.push(`<table${columns ? ' class="report-news-table"' : ""}><thead>${head}</thead><tbody>${body}</tbody></table>`);
      continue;
    }

    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      const level = heading[1].length;
      out.push(`<h${level}>${inline(heading[2])}</h${level}>`);
      i += 1;
      continue;
    }

    if (isUnorderedList(line) || isOrderedList(line)) {
      const ordered = isOrderedList(line);
      const pattern = ordered ? /^\s*\d+\.\s+/ : /^\s*[-*]\s+/;
      const tag = ordered ? "ol" : "ul";
      const items = [];
      while (i < lines.length && (ordered ? isOrderedList(lines[i]) : isUnorderedList(lines[i]))) {
        items.push(`<li>${inline(lines[i].replace(pattern, ""))}</li>`);
        i += 1;
      }
      out.push(`<${tag}>${items.join("")}</${tag}>`);
      continue;
    }

    if (isQuote(line)) {
      const quote = [];
      while (i < lines.length && isQuote(lines[i])) {
        quote.push(lines[i].replace(/^\s*&gt;\s?/, ""));
        i += 1;
      }
      const className = quote[0].startsWith("生成依据：") ? ' class="report-signal-basis"'
        : /^\*\*数据限制\*\*(?:　|\s*$)/.test(quote[0]) ? ' class="report-quality-note"' : "";
      out.push(`<blockquote${className}>${quote.map((item) => inline(item)).join("<br>")}</blockquote>`);
      continue;
    }

    if (/^\s*(---+|\*\*\*+)\s*$/.test(line)) {
      out.push("<hr>");
      i += 1;
      continue;
    }

    if (line.trim() === "") {
      i += 1;
      continue;
    }

    const paragraph = [line];
    i += 1;
    while (i < lines.length && lines[i].trim() !== "" && !isBlockStart(lines[i])) {
      paragraph.push(lines[i]);
      i += 1;
    }
    out.push(`<p>${inline(paragraph.join("<br>"))}</p>`);
  }
  return out.join("");
}
