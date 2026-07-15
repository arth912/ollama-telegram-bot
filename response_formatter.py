from __future__ import annotations

import html
import re

from html_pages import clean_rich_html


MARKDOWN_HINT_RE = re.compile(
    r"(^#{1,6}\s+|^\s*[-*]\s+|^\s*\d+[.)]\s+|\*\*[^*]+\*\*|```|\|.+\|)",
    re.MULTILINE,
)


def looks_like_markdown(text: str) -> bool:
    return bool(MARKDOWN_HINT_RE.search(text or ""))


def _fallback_markdown_to_html(text: str) -> str:
    lines = (text or "").splitlines()
    html_parts: list[str] = []
    list_stack: list[str] = []
    paragraph: list[str] = []
    in_code = False
    code_lines: list[str] = []

    def inline(value: str) -> str:
        value = html.escape(value)
        value = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", value)
        value = re.sub(r"`([^`]+)`", r"<code>\1</code>", value)
        return value

    def flush_paragraph() -> None:
        if paragraph:
            html_parts.append(f"<p>{inline(' '.join(paragraph).strip())}</p>")
            paragraph.clear()

    def close_lists() -> None:
        while list_stack:
            html_parts.append(f"</{list_stack.pop()}>")

    def is_table_separator(value: str) -> bool:
        cells = [cell.strip() for cell in value.strip().strip("|").split("|")]
        return bool(cells) and all(re.fullmatch(r":?-{3,}:?", cell or "") for cell in cells)

    i = 0
    while i < len(lines):
        raw_line = lines[i]
        line = raw_line.rstrip()
        stripped = line.strip()

        if stripped.startswith("```"):
            flush_paragraph()
            close_lists()
            if in_code:
                html_parts.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
                code_lines.clear()
                in_code = False
            else:
                in_code = True
            i += 1
            continue

        if in_code:
            code_lines.append(raw_line)
            i += 1
            continue

        if not stripped:
            flush_paragraph()
            close_lists()
            i += 1
            continue

        if (
            "|" in stripped
            and i + 1 < len(lines)
            and is_table_separator(lines[i + 1])
        ):
            flush_paragraph()
            close_lists()
            headers = [cell.strip() for cell in stripped.strip("|").split("|")]
            rows: list[list[str]] = []
            i += 2
            while i < len(lines) and "|" in lines[i].strip():
                rows.append([cell.strip() for cell in lines[i].strip().strip("|").split("|")])
                i += 1

            html_parts.append("<table><thead><tr>")
            for header in headers:
                html_parts.append(f"<th>{inline(header)}</th>")
            html_parts.append("</tr></thead><tbody>")
            for row in rows:
                html_parts.append("<tr>")
                for cell in row:
                    html_parts.append(f"<td>{inline(cell)}</td>")
                html_parts.append("</tr>")
            html_parts.append("</tbody></table>")
            continue

        heading = re.match(r"^(#{1,6})\s+(.+)$", stripped)
        if heading:
            flush_paragraph()
            close_lists()
            level = min(len(heading.group(1)), 4)
            html_parts.append(f"<h{level}>{inline(heading.group(2))}</h{level}>")
            i += 1
            continue

        unordered = re.match(r"^\s*[-*]\s+(.+)$", line)
        ordered = re.match(r"^\s*\d+[.)]\s+(.+)$", line)
        if unordered or ordered:
            flush_paragraph()
            tag = "ul" if unordered else "ol"
            if not list_stack or list_stack[-1] != tag:
                close_lists()
                html_parts.append(f"<{tag}>")
                list_stack.append(tag)
            item_text = (unordered or ordered).group(1)
            html_parts.append(f"<li>{inline(item_text)}</li>")
            i += 1
            continue

        close_lists()
        paragraph.append(stripped)
        i += 1

    if in_code:
        html_parts.append(f"<pre><code>{html.escape(chr(10).join(code_lines))}</code></pre>")
    flush_paragraph()
    close_lists()
    return "\n".join(html_parts)


def response_to_html(text: str) -> str:
    source = text or ""
    if looks_like_markdown(source):
        try:
            import markdown

            converted = markdown.markdown(
                source,
                extensions=["extra", "fenced_code", "sane_lists", "nl2br"],
                output_format="html5",
            )
        except Exception:
            converted = _fallback_markdown_to_html(source)
        return clean_rich_html(converted)
    return clean_rich_html(source)
