from __future__ import annotations

import re
import tempfile
from html import escape
from pathlib import Path

from html_pages import build_response_document, clean_rich_html


class HtmlToPdfError(RuntimeError):
    pass


PDF_ENTITY_REPLACEMENTS = {
    "&nbsp;": " ",
    "&#160;": " ",
    "&#xa0;": " ",
    "&#xA0;": " ",
    "&#8239;": " ",
    "&#x202f;": " ",
    "&#x202F;": " ",
    "&#8209;": "-",
    "&#x2011;": "-",
    "&shy;": "-",
}

PDF_CHAR_REPLACEMENTS = str.maketrans(
    {
        "\u00a0": " ",
        "\u1680": " ",
        "\u180e": "",
        "\u2000": " ",
        "\u2001": " ",
        "\u2002": " ",
        "\u2003": " ",
        "\u2004": " ",
        "\u2005": " ",
        "\u2006": " ",
        "\u2007": " ",
        "\u2008": " ",
        "\u2009": " ",
        "\u200a": " ",
        "\u200b": "",
        "\u200c": "",
        "\u200d": "",
        "\u202f": " ",
        "\u205f": " ",
        "\u3000": " ",
        "\ufeff": "",
        "\u00ad": "-",
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
    }
)


def _safe_filename(value: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return name[:80] or "telegram_response"


def _normalize_pdf_html(html: str) -> str:
    normalized = html or ""
    for entity, replacement in PDF_ENTITY_REPLACEMENTS.items():
        normalized = normalized.replace(entity, replacement)
    return normalized.translate(PDF_CHAR_REPLACEMENTS)


def _build_pdf_document(body_html: str, title: str) -> str:
    safe_title = escape(_normalize_pdf_html(title))
    safe_body = _normalize_pdf_html(clean_rich_html(body_html))
    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <title>{safe_title}</title>
  <style>
    @page {{
      size: A4;
      margin: 18mm 16mm;
    }}
    body {{
      color: #172033;
      font-family: Arial, Helvetica, sans-serif;
      font-size: 10.5pt;
      line-height: 1.5;
    }}
    .doc-header {{
      border-bottom: 1px solid #d9dee8;
      margin-bottom: 14px;
      padding-bottom: 10px;
    }}
    .doc-label {{
      color: #2563eb;
      font-size: 8pt;
      font-weight: bold;
      text-transform: uppercase;
    }}
    h1 {{
      color: #111827;
      font-size: 20pt;
      line-height: 1.2;
      margin: 3px 0 0;
    }}
    h2 {{
      color: #111827;
      font-size: 15pt;
      margin: 16px 0 7px;
      padding-bottom: 5px;
      border-bottom: 1px solid #d9dee8;
    }}
    h3 {{
      color: #111827;
      font-size: 12.5pt;
      margin: 13px 0 6px;
    }}
    p {{ margin: 0 0 9px; }}
    ul, ol {{ margin: 6px 0 10px; padding-left: 18px; }}
    li {{ margin-bottom: 3px; }}
    table {{
      width: 100%;
      border-collapse: collapse;
      margin: 12px 0;
      font-size: 9.5pt;
    }}
    th {{
      background-color: #e8f0ff;
      color: #172554;
      font-weight: bold;
      text-align: left;
    }}
    th, td {{
      border: 0.7pt solid #d9dee8;
      padding: 6px 7px;
      vertical-align: top;
    }}
    blockquote {{
      border-left: 3pt solid #2563eb;
      background-color: #f7f8fb;
      color: #344054;
      margin: 11px 0;
      padding: 8px 10px;
    }}
    pre {{
      background-color: #101828;
      color: #eef4ff;
      padding: 9px;
      white-space: pre-wrap;
      font-family: Consolas, monospace;
      font-size: 8.5pt;
    }}
    code {{
      background-color: #eef1f6;
      font-family: Consolas, monospace;
      font-size: 9pt;
      padding: 1px 3px;
    }}
    pre code {{
      background-color: #101828;
      color: #eef4ff;
      padding: 0;
    }}
    figure, .chart {{
      border: 0.7pt solid #d9dee8;
      background-color: #f7f8fb;
      margin: 12px 0;
      padding: 8px;
    }}
  </style>
</head>
<body>
  <div class="doc-header">
    <div class="doc-label">AI Response</div>
    <h1>{safe_title}</h1>
  </div>
  {safe_body}
</body>
</html>"""


def _render_with_playwright(document_html: str, output_path: Path) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise HtmlToPdfError(
            "Missing dependency: install Playwright with `python -m pip install -r requirements.txt` "
            "and run `python -m playwright install chromium`."
        ) from exc

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1240, "height": 1754})
            page.emulate_media(media="print")
            page.set_content(document_html, wait_until="networkidle")
            page.pdf(
                path=str(output_path),
                format="A4",
                print_background=True,
                prefer_css_page_size=True,
                margin={
                    "top": "16mm",
                    "right": "14mm",
                    "bottom": "16mm",
                    "left": "14mm",
                },
            )
        finally:
            browser.close()


def _render_with_xhtml2pdf(document_html: str, output_path: Path) -> None:
    try:
        from xhtml2pdf import pisa
    except ImportError as exc:
        raise HtmlToPdfError(
            "Missing dependency: install xhtml2pdf with `python -m pip install -r requirements.txt`."
        ) from exc

    with output_path.open("wb") as pdf_file:
        result = pisa.CreatePDF(document_html, dest=pdf_file, encoding="utf-8")

    if result.err:
        raise HtmlToPdfError("HTML to PDF conversion failed.")


def render_html_to_pdf(body_html: str, title: str = "Telegram Bot Response") -> str:
    output_dir = Path(tempfile.gettempdir()) / "ollama_telegram_bot_pdfs"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{_safe_filename(title)}.pdf"

    normalized_body = _normalize_pdf_html(body_html)
    normalized_title = _normalize_pdf_html(title)
    browser_document = build_response_document(normalized_body, normalized_title)

    try:
        _render_with_playwright(browser_document, output_path)
    except Exception as browser_exc:
        fallback_document = _build_pdf_document(normalized_body, normalized_title)
        try:
            _render_with_xhtml2pdf(fallback_document, output_path)
        except Exception as fallback_exc:
            raise HtmlToPdfError(
                "Browser PDF generation failed and fallback PDF generation also failed. "
                f"Browser error: {browser_exc}; fallback error: {fallback_exc}"
            ) from fallback_exc

    return str(output_path)
