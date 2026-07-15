from html import escape
from html.parser import HTMLParser


TELEGRAM_ALLOWED_TAGS = {
    "a",
    "b",
    "blockquote",
    "code",
    "del",
    "em",
    "i",
    "ins",
    "pre",
    "s",
    "strike",
    "strong",
    "u",
}

BLOCK_TAGS = {
    "article",
    "body",
    "br",
    "div",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "head",
    "html",
    "li",
    "p",
    "section",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
    "ul",
    "ol",
}


class TelegramHTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.parts: list[str] = []
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "br":
            self._newline()
            return
        if tag not in TELEGRAM_ALLOWED_TAGS:
            if tag in BLOCK_TAGS:
                self._newline()
            else:
                self.parts.append(escape(self.get_starttag_text() or f"<{tag}>", quote=False))
            return
        if tag == "a":
            href = ""
            for name, value in attrs:
                if name.lower() == "href" and value:
                    href = value
                    break
            if href:
                self.parts.append(f'<a href="{escape(href, quote=True)}">')
                self.stack.append(tag)
            return
        self.parts.append(f"<{tag}>")
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag not in TELEGRAM_ALLOWED_TAGS:
            if tag in BLOCK_TAGS:
                self._newline()
            else:
                self.parts.append(escape(f"</{tag}>", quote=False))
            return
        if tag in self.stack:
            while self.stack:
                open_tag = self.stack.pop()
                self.parts.append(f"</{open_tag}>")
                if open_tag == tag:
                    break

    def handle_data(self, data: str) -> None:
        self.parts.append(escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        self.parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.parts.append(f"&#{name};")

    def close(self) -> None:
        super().close()
        while self.stack:
            self.parts.append(f"</{self.stack.pop()}>")

    def _newline(self) -> None:
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")


def sanitize_telegram_html(value: str) -> str:
    parser = TelegramHTMLSanitizer()
    parser.feed(value or "")
    parser.close()
    return "".join(parser.parts).strip()
