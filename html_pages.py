from __future__ import annotations

import re
from html import escape
from html.parser import HTMLParser


UNSAFE_TAG_RE = re.compile(
    r"<\s*(script|iframe|object|embed|link|meta|base)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
UNSAFE_SELF_CLOSING_RE = re.compile(
    r"<\s*(script|iframe|object|embed|link|meta|base)\b[^>]*?/?>",
    re.IGNORECASE | re.DOTALL,
)
EVENT_ATTR_RE = re.compile(r"\s+on[a-z]+\s*=\s*(['\"]).*?\1", re.IGNORECASE | re.DOTALL)
JS_URL_RE = re.compile(r"(href|src)\s*=\s*(['\"])\s*javascript:.*?\2", re.IGNORECASE | re.DOTALL)


class TextPreviewParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def clean_rich_html(html: str) -> str:
    cleaned = UNSAFE_TAG_RE.sub("", html or "")
    cleaned = UNSAFE_SELF_CLOSING_RE.sub("", cleaned)
    cleaned = EVENT_ATTR_RE.sub("", cleaned)
    cleaned = JS_URL_RE.sub(r'\1="#"', cleaned)
    return cleaned.strip() or "<p>No content was returned.</p>"


def html_preview(html: str, limit: int = 700) -> str:
    parser = TextPreviewParser()
    parser.feed(clean_rich_html(html))
    text = " ".join("".join(parser.parts).split())
    if len(text) > limit:
        return text[: limit - 3].rstrip() + "..."
    return text


def build_response_document(body_html: str, title: str = "Telegram Bot Response") -> str:
    safe_title = escape(title)
    safe_body = clean_rich_html(body_html)
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{safe_title}</title>
  <style>
    @page {{ size: A4; margin: 18mm 16mm; }}
    :root {{
      color-scheme: light;
      --ink: #162033;
      --muted: #5d6678;
      --line: #d9dee8;
      --panel: #f7f8fb;
      --accent: #2563eb;
      --accent-soft: #e8f0ff;
      --code-bg: #101828;
      --code-ink: #eef4ff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: #eef1f6;
      color: #162033;
      color: var(--ink);
      font-family: Arial, Helvetica, sans-serif;
      font-size: 16px;
      line-height: 1.62;
    }}
    main {{
      width: min(980px, calc(100% - 28px));
      margin: 18px auto;
      background: #ffffff;
      border: 1px solid #d9dee8;
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 28px;
    }}
    .doc-header {{
      border-bottom: 1px solid #d9dee8;
      border-bottom: 1px solid var(--line);
      margin-bottom: 24px;
      padding-bottom: 16px;
    }}
    .doc-label {{
      color: #2563eb;
      color: var(--accent);
      font-size: 12px;
      font-weight: 700;
      letter-spacing: .08em;
      text-transform: uppercase;
    }}
    h1, h2, h3, h4 {{
      color: #111827;
      line-height: 1.25;
      margin: 1.2em 0 .45em;
    }}
    h1 {{ font-size: 30px; margin-top: 0; }}
    h2 {{
      font-size: 23px;
      border-bottom: 1px solid #d9dee8;
      border-bottom: 1px solid var(--line);
      padding-bottom: 7px;
    }}
    h3 {{ font-size: 18px; }}
    p {{ margin: 0 0 13px; }}
    a {{ color: #2563eb; color: var(--accent); }}
    ul, ol {{ padding-left: 24px; }}
    li {{ margin: 5px 0; }}
    table {{
      width: 100%;
      border-collapse: collapse;
      margin: 18px 0;
      font-size: 14px;
      overflow-wrap: anywhere;
    }}
    th {{
      background: #e8f0ff;
      background: var(--accent-soft);
      color: #172554;
      font-weight: 700;
      text-align: left;
    }}
    th, td {{
      border: 1px solid var(--line);
      border: 1px solid #d9dee8;
      padding: 9px 10px;
      vertical-align: top;
    }}
    tr:nth-child(even) td {{ background: #fafbfe; }}
    blockquote {{
      border-left: 4px solid #2563eb;
      border-left: 4px solid var(--accent);
      background: #f7f8fb;
      background: var(--panel);
      margin: 18px 0;
      padding: 12px 15px;
      color: #344054;
    }}
    pre {{
      background: #101828;
      background: var(--code-bg);
      color: #eef4ff;
      color: var(--code-ink);
      border-radius: 8px;
      overflow-x: auto;
      padding: 14px;
      white-space: pre-wrap;
    }}
    code {{
      background: #eef1f6;
      border-radius: 4px;
      font-family: Consolas, "Courier New", monospace;
      padding: 2px 5px;
    }}
    pre code {{
      background: transparent;
      color: inherit;
      padding: 0;
    }}
    svg {{
      max-width: 100%;
      height: auto;
      display: block;
      margin: 18px 0;
    }}
    .chart, figure {{
      margin: 18px 0;
      padding: 14px;
      border: 1px solid #d9dee8;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #f7f8fb;
      background: var(--panel);
    }}
    @media (max-width: 640px) {{
      body {{ font-size: 15px; }}
      main {{
        width: 100%;
        min-height: 100vh;
        margin: 0;
        border: 0;
        border-radius: 0;
        padding: 18px;
      }}
      table {{ display: block; overflow-x: auto; }}
    }}
    @media print {{
      body {{ background: #ffffff; font-size: 11pt; }}
      main {{
        width: auto;
        margin: 0;
        border: 0;
        border-radius: 0;
        padding: 0;
      }}
      .doc-header {{ margin-bottom: 16px; }}
      pre {{ white-space: pre-wrap; }}
    }}
  </style>
</head>
<body>
  <main>
    <header class="doc-header">
      <div class="doc-label">AI Response</div>
      <h1>{safe_title}</h1>
    </header>
    <article>
      {safe_body}
    </article>
  </main>
</body>
</html>"""
