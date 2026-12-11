"""The Actor's extraction logic, SDK-free (nix-apify overlay).

Keep everything that turns a page into records here, with no `import apify`: tests/ run it offline under
Nix, while the SDK exists only in the Actor's Docker image. my_actor/main.py pushes exactly what this
returns, so the image runs the tested code. This starter takes every h1-h6 heading (as Apify's python-start
did with Beautiful Soup, here with the standard library) as an item.v1 record (records/item.v1.json).
"""

from __future__ import annotations

from html.parser import HTMLParser

HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")


class _Headings(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict[str, str]] = []
        self._open: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in HEADINGS and self._open is None:
            self._open, self._text = tag, []

    def handle_endtag(self, tag: str) -> None:
        if tag == self._open:
            self.items.append({"level": tag, "text": "".join(self._text)})
            self._open = None

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._text.append(data)


def extract(html: str) -> list[dict[str, str]]:
    """Every heading of `html`, in document order, as {"level": "h1".."h6", "text": ...}."""
    parser = _Headings()
    parser.feed(html)
    parser.close()
    return parser.items
