"""Lossless private-message paging within Discord's UTF-16 limit."""
import re
from collections.abc import Iterable, Iterator

LIMIT = 2000
_MARKDOWN = re.compile(r"([\\*_~|`\[\]<>()#>+.\-])")


def units(text: str) -> int:
    return len(text.encode("utf-16-le", errors="surrogatepass")) // 2


def escape(text: str) -> str:
    return _MARKDOWN.sub(r"\\\1", text).replace("@", "@\u200b")


def _atoms(text: str) -> Iterator[str]:
    i = 0
    while i < len(text):
        size = 2 if i + 1 < len(text) and (text[i] == "\\" or text[i:i + 2] == "@\u200b") else 1
        yield text[i:i + size]
        i += size


def pages(lines: Iterable[str], header: str = "", footer: str = "", *, escaped: bool = False) -> list[str]:
    """Keep whole lines when possible; escaped=True accepts already-safe display rows."""
    room = LIMIT - units(header) - units(footer)
    if room < 3:
        raise ValueError("page wrappers leave too little room")
    out: list[str] = []
    current: list[str] = []
    used = 0
    for line in lines:
        body = line if escaped else escape(line)
        text = ("\n" if current else "") + body
        size = units(text)
        if used + size <= room:
            current.append(text)
            used += size
        elif units(body) <= room:
            out.append(header + "".join(current) + footer)
            current, used = [body], units(body)
        else:
            for atom in _atoms(text):
                size = units(atom)
                if used + size > room:
                    out.append(header + "".join(current) + footer)
                    current, used = [], 0
                current.append(atom)
                used += size
    return [*out, header + "".join(current) + footer]
