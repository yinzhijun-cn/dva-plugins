"""将 Confluence body.view 常用 HTML 结构转为便于阅读的 Markdown。"""

import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit


MARKS = {"s": "~~", "strike": "~~", "del": "~~", "strong": "**", "b": "**", "em": "*", "i": "*"}


class PageMarkdown(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base = base + "/"
        self.parts = []
        self.lists = []
        self.pre = False
        self.skip = 0
        self.link = None
        self.spans = []
        self.cell = False
        self.row = []
        self.first_row = True

    def newline(self):
        if self.cell:
            self.parts.append(" ")
        elif self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1
        if self.skip:
            return
        if tag == "br":
            self.newline()
        if self.pre:
            return
        if tag in ("div", "p", "section", "blockquote"):
            if not (self.parts and self.parts[-1].endswith(("- ", ". "))):
                self.newline()
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.newline()
            self.parts.append("#" * int(tag[1]) + " ")
        elif tag == "pre":
            self.newline()
            self.parts.append("~~~\n")
            self.pre = True
        elif tag == "code":
            self.parts.append("`")
        elif tag in MARKS:
            self.parts.append(MARKS[tag])
        elif tag == "span":
            style = dict(attrs).get("style") or ""
            mark = "~~" if "line-through" in style.lower() else ""
            self.spans.append(mark)
            if mark:
                self.parts.append(mark)
        elif tag in ("ol", "ul"):
            self.lists.append(0 if tag == "ol" else None)
        elif tag == "li":
            self.newline()
            marker = "- "
            if self.lists and self.lists[-1] is not None:
                self.lists[-1] += 1
                marker = f"{self.lists[-1]}. "
            self.parts.append("  " * (len(self.lists) - 1) + marker)
        elif tag == "a":
            href = dict(attrs).get("href")
            if href:
                try:
                    target = urljoin(self.base, href)
                    if urlsplit(target).scheme in ("http", "https"):
                        self.link = target
                        self.parts.append("[")
                except ValueError:
                    pass
        elif tag == "img":
            alt = dict(attrs).get("alt")
            if alt:
                self.parts.append(f"[图片：{alt}]")
        elif tag == "table":
            self.first_row = True
            self.newline()
        elif tag in ("th", "td"):
            self.cell = True
            self.cell_start = len(self.parts)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.skip = max(0, self.skip - 1)
            return
        if self.skip or (self.pre and tag != "pre"):
            return
        if tag == "pre":
            self.pre = False
            self.newline()
            self.parts.append("~~~")
            self.newline()
        elif tag == "code":
            self.parts.append("`")
        elif tag in MARKS:
            self.parts.append(MARKS[tag])
        elif tag == "span" and self.spans:
            mark = self.spans.pop()
            if mark:
                self.parts.append(mark)
        elif tag == "a" and self.link:
            self.parts.append("](" + self.link.replace(")", "%29") + ")")
            self.link = None
        elif tag in ("ol", "ul") and self.lists:
            self.lists.pop()
            self.newline()
        elif tag in ("th", "td") and self.cell:
            self.cell = False
            self.row.append("".join(self.parts[self.cell_start:]).strip().replace("|", r"\|"))
            del self.parts[self.cell_start:]
        elif tag == "tr" and self.row:
            self.parts.extend(["| " + " | ".join(self.row) + " |", "\n"])
            if self.first_row:
                self.parts.extend(["| " + " | ".join(["---"] * len(self.row)) + " |", "\n"])
                self.first_row = False
            self.row = []
        elif tag in ("p", "div", "li", "section", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"):
            self.newline()

    def handle_data(self, data):
        if self.skip:
            return
        if not self.pre:
            data = re.sub(r"\s+", " ", data)
            if not self.parts or self.parts[-1].endswith(("\n", " ")):
                data = data.lstrip()
        if data:
            self.parts.append(data)


def to_markdown(html, base):
    parser = PageMarkdown(base)
    parser.feed(html)
    parser.close()
    return "".join(parser.parts).strip()
