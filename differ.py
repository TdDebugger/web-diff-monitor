from dataclasses import dataclass
import difflib
import hashlib
from html.parser import HTMLParser
import re

_SKIP_TAGS = {"script", "style", "noscript", "svg", "template"}

_BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "br",
    "dd",
    "details",
    "div",
    "dl",
    "dt",
    "fieldset",
    "figcaption",
    "figure",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "summary",
    "title",
    "tr",
    "ul",
}

_CELL_TAGS = {"td", "th"}
_WHITESPACE_RE = re.compile(r"[ \t\r\f\v\u00a0]+")


@dataclass
class DiffResult:
    changed: bool
    diff_text: str
    added_lines: int
    removed_lines: int


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0:
            if t in _CELL_TAGS:
                self._parts.append(" ")
            elif t in _BLOCK_TAGS:
                self._parts.append("\n")

    def handle_startendtag(
        self, tag: str, attrs: list[tuple[str, str | None]]
    ) -> None:
        t = tag.lower()
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def get_text(self) -> str:
        return normalize_lines("".join(self._parts))


def normalize_lines(text: str) -> str:
    """Collapse horizontal whitespace and drop empty lines for stable diffing."""
    lines = [_WHITESPACE_RE.sub(" ", line).strip()
             for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def extract_visible_text(raw_content: str, content_type: str = "text/html") -> str:
    """Extract normalized visible text from HTML, or normalize plain text directly."""
    if not raw_content:
        return ""

    media_type = content_type.split(";", 1)[0].strip().lower()
    if media_type and "html" not in media_type and "xml" not in media_type:
        return normalize_lines(raw_content)

    parser = _VisibleTextParser()
    parser.feed(raw_content)
    parser.close()
    return parser.get_text()


def compute_hash(normalized_text: str) -> str:
    """Return the SHA-256 hex digest for normalized page text."""
    return hashlib.sha256(normalized_text.encode("utf-8")).hexdigest()


def generate_diff(
    old_text: str,
    new_text: str,
    *,
    from_label: str = "previous",
    to_label: str = "current",
    context_lines: int = 3,
) -> DiffResult:
    """Generate a unified diff between two normalized snapshots."""
    if old_text == new_text:
        return DiffResult(changed=False, diff_text="", added_lines=0, removed_lines=0)

    diff_lines = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=from_label,
            tofile=to_label,
            lineterm="",
            n=context_lines,
        )
    )
    added = sum(
        1 for line in diff_lines if line.startswith("+") and not line.startswith("+++")
    )
    removed = sum(
        1 for line in diff_lines if line.startswith("-") and not line.startswith("---")
    )
    return DiffResult(
        changed=bool(diff_lines),
        diff_text="\n".join(diff_lines),
        added_lines=added,
        removed_lines=removed,
    )


if __name__ == "__main__":
    old_html = (
        "<h1>Status</h1><p>API: Online</p>"
        "<script>const ts = 123;</script><p>Plan: $19/mo</p>"
    )
    new_html = (
        "<h1>Status</h1><p>API: Online</p>"
        "<script>const ts = 999;</script><p>Plan: $29/mo</p>"
    )
    old_clean = extract_visible_text(old_html)
    new_clean = extract_visible_text(new_html)
    result = generate_diff(old_clean, new_clean)
    print(
        f"Changed: {result.changed} (+{result.added_lines} / -{result.removed_lines})")
    print(result.diff_text)
