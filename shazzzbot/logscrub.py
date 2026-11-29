from __future__ import annotations

import argparse
import base64
import binascii
import ipaddress
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from urllib.parse import unquote

_PROTECTED = re.compile(r"\[redacted\]|\[token\]|<(?:id|ip|mac|email|term)-[0-9]+>")
_AUTH = re.compile(r'''(?i)(?<![\w-])[A-Za-z0-9_-]*authorization\\*["']?[ \t]*[:=][ \t]*''')
_COOKIE = re.compile(r'''(?i)(?<![\w-])(?:cookie|set-cookie)\\*["']?[ \t]*[:=][ \t]*''')
_ASSIGN = re.compile(r'''(?<![\w-])([A-Za-z_][A-Za-z0-9_-]*)\\*["']?[ \t]*[:=][ \t]*''')
_SECRET = re.compile(r"(?i)(?:^|[_-])(?:token|key|secret|password|passwd|pass)$|api[_-]?key|"
                     r"^(?:shazzzbot_)?relay(?:_[0-9]+)?$")
_BARE = re.compile(r'''[^\s"',}\])]+''')
_UNQUOTED = re.compile(r"\S+")
_ID_VALUE = re.compile(r"[0-9]{17,20}(?![A-Za-z0-9_])")
_SGR = re.compile(r"\x1b\[[0-9;:]*m")
_QUOTE = re.compile(r'''\\*["']''')
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*\Z")
_TOKEN_FIELD = re.compile(r"(?i)token[ \t]*=[ \t]*")
_USERINFO = re.compile(r"://")
_AUTHORITY = re.compile(r"[^/?#\s]+")
_QUERY = re.compile(r'''[?&]([^?=&\s#"']+)=''')
_QUERY_SECRET = re.compile(r"(?i)key|token|pass|secret|auth|sig")
_QUERY_VALUE = re.compile(r'''[^&\s#"']+''')
_WEBHOOK = re.compile(r"(?i)(https?:(?:\\?/){2}(?:canary\.|ptb\.)?discord(?:app)?\.com\\?/"
                      r"(?:api\\?/(?:v[0-9]+\\?/)?)?webhooks\\?/[0-9]{1,20}\\?/)([A-Za-z0-9_-]+)")
_CURL = re.compile(r"(?<![\w-])curl(?![\w-])")
_EOL = re.compile(r"[\r\n]")
_OPTION_BEFORE = re.compile(r"(?:^|\s)-[\w-]+[ \t]*=?[ \t]*\Z")
_USER_OPTION = re.compile(r"--(?:proxy-)?user(=?)|-[A-Za-z0-9]*?u()")
_INTERACTION = re.compile(r'''(/interactions/)([0-9]{17,20}/)([^/\s?#"'<>]+)(?=/)''')
_GITHUB = re.compile(r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,}|"
                     r"github_pat_[A-Za-z0-9_]{22,})(?![A-Za-z0-9_])")
_DISCORD = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_-]{2,64})\."
                      r"[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}(?![A-Za-z0-9_-])")
_ID_NAMES = frozenset({"channel", "message", "guild", "user", "actor", "author", "role", "webhook",
                       "application", "id"})
_SNOW = re.compile(r"[0-9]{17,20}\Z")
_CONTEXT_ID = re.compile(r"(?i)(\b(?:channel|message|guild|user|actor|author|role|webhook|application|id)[ \t]+)"
                         r"([0-9]{17,20})(?![A-Za-z0-9_])")
_ROUTE_ID = re.compile(r"(\\?/(?:channels|guilds|webhooks|users|applications|messages|roles|interactions)\\?/)"
                       r"([0-9]{17,20})(?![A-Za-z0-9_])")
_LINK = re.compile(r"(?i)(?<![\w.-])(?:https?://)?(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/"
                   r"(?:@me|[0-9]{17,20})(?:/[0-9]{17,20}){1,2}(?![0-9/])")
_MENTION_ID = re.compile(r"(<(?:@!?|@&|#))([0-9]{17,20})(>)")
_AUDIT_ID = re.compile(r"(\baudit:[^\r\n(]{0,128}\()([0-9]{17,20})(\))")
_IP = re.compile(r"[A-Za-z0-9_.:%-]+")
_MAC = re.compile(r"(?<![\w:-])(?:(?:[A-Fa-f0-9]{2}:){5}[A-Fa-f0-9]{2}|"
                  r"(?:[A-Fa-f0-9]{2}-){5}[A-Fa-f0-9]{2})(?![\w:-])")
_EMAIL = re.compile(r"(?<![A-Za-z0-9_.%+-])[A-Za-z0-9_.%+-]+@"
                    r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9_-])")
CATEGORIES = ("token", "auth", "userinfo", "query", "assignment", "id", "ip", "mac", "email", "term")
Replacer = Callable[[str, str], str]


def _protected(text: str, transform: Callable[[str], str]) -> str:
    out: list[str] = []
    start = 0
    for match in _PROTECTED.finditer(text):
        out.extend((transform(text[start:match.start()]), match[0]))
        start = match.end()
    out.append(transform(text[start:]))
    return "".join(out)


def _value_end(text: str, start: int, bare: re.Pattern[str] = _BARE) -> int:
    if start == len(text) or text[start].isspace():
        return start
    marker = _PROTECTED.match(text, start)
    if marker is not None:
        tail = bare.match(text, marker.end())
        return tail.end() if tail else marker.end()
    opening = _QUOTE.match(text, start)
    if opening is not None and len(opening[0]) > 1:
        width = len(opening[0]) - 1
        quote, end = opening[0][-1], opening.end()
        while end < len(text) and text[end] not in "\r\n":
            before = end
            while end < len(text) and text[end] == "\\":
                end += 1
            if end < len(text) and text[end] == quote and (end - before) % (2 * (width + 1)) == width:
                return end + 1
            end += 1
        return min(end, len(text.rstrip("\r\n")))
    if text[start] in "\"'":
        quote, end = text[start], start + 1
        while end < len(text) and text[end] not in "\r\n":
            if text[end] == "\\":
                end += 2
            elif text[end] == quote:
                return end + 1
            else:
                end += 1
        return min(end, len(text.rstrip("\r\n")))
    match = bare.match(text, start)
    return match.end() if match else start


def _array_end(text: str, start: int) -> int:
    quote, end = "", start + 1
    while end < len(text) and text[end] not in "\r\n":
        character = text[end]
        if quote and character == "\\":
            end += 1
        elif quote and character == quote:
            quote = ""
        elif not quote and character in "\"'":
            quote = character
        elif not quote and character == "]":
            return end + 1
        end += 1
    return end


def _arg_end(text: str, start: int, limit: int) -> int:
    end, quote = start, ""
    while end < limit:
        character = text[end]
        if character == "\\" and quote != "'":
            end += 2
            continue
        if quote:
            quote = "" if character == quote else quote
        elif character in "\"'":
            quote = character
        elif character.isspace() or (character in ";|&" and end > start):
            break
        end += 1
    return min(end, limit)


def _curl_users(text: str, start: int, limit: int) -> tuple[list[tuple[int, int]], int]:
    spans, pending, cursor = [], False, start
    while cursor < limit:
        while cursor < limit and text[cursor].isspace():
            cursor += 1
        if cursor >= limit or text[cursor] in ";|&":
            break
        end = _arg_end(text, cursor, limit)
        quote = text[cursor] if text[cursor] in "\"'" else ""
        inner = cursor + bool(quote)
        close = end - 1 if quote and end - 1 > cursor and text[end - 1] == quote else end
        if pending:
            spans.append((cursor, end))
        option = _USER_OPTION.match(text, inner, close)
        pending = option is not None and option.end() == close and not option[1]
        if option is not None and option.end() < close:
            spans.append((option.end(), close))
        cursor = max(end, cursor + 1)
    return spans, cursor


def _curl(text: str, replace: Replacer) -> str:
    out: list[str] = []
    previous = at = line_end = 0
    while (line := _CURL.search(text, at)) is not None:
        at = line.end()
        if _OPTION_BEFORE.search(text, max(line.start() - 64, previous), line.start()):
            continue
        if line_end < at:
            eol = _EOL.search(text, at)
            line_end = eol.start() if eol is not None else len(text)
        spans, at = _curl_users(text, at, line_end)
        for start, end in spans:
            value = text[start:end]
            if ":" in value:
                out.extend((text[previous:start], _quoted(value, replace("userinfo", value))))
                previous = end
    out.append(text[previous:])
    return "".join(out)


def _unquote(value: str) -> str:
    opening = _QUOTE.match(value)
    if opening is not None:
        size = len(opening[0])
        return value[size:-size] if len(value) >= 2 * size and value.endswith(opening[0]) else value[size:]
    return value


def _quoted(value: str, replacement: str) -> str:
    opening = _QUOTE.match(value)
    if opening is not None:
        closed = len(value) >= 2 * len(opening[0]) and value.endswith(opening[0])
        return opening[0] + replacement + (opening[0] if closed else "")
    return replacement


def _values(text: str, pattern: re.Pattern[str], transform: Callable[[str, str], str | None],
            *, authorization: bool = False, ids: bool = False, header: bool = False) -> str:
    out: list[str] = []
    previous, consumed = 0, 0
    for match in pattern.finditer(text):
        if match.start() < consumed:
            continue
        if not authorization and not header:
            key = match[1].lower()
            if ids:
                if key not in _ID_NAMES and not key.endswith("_id"):
                    continue
            elif _SECRET.search(key) is None or (match.start() > 0 and text[match.start() - 1] in "?&"):
                continue
        start = match.end()
        following = _ASSIGN.match(text, start)
        if not authorization and not header and text[start - 1] in " \t" and following is not None \
                and _SECRET.search(following[1]):
            continue
        numeric = _ID_VALUE.match(text, start) if ids else None
        array = _array_end(text, start) if (authorization or header) and text.startswith("[", start) else None
        if array is not None:
            end = array
        elif numeric is not None:
            end = numeric.end()
        elif header and _QUOTE.match(text, start) is None:
            end = start
            while end < len(text) and text[end] not in "\r\n":
                end += 1
        else:
            whole = not authorization and not ids and not header and (
                match[0].rstrip(" \t").endswith("=") or
                re.fullmatch(r"(?:shazzzbot_)?relay(?:_[0-9]+)?", match[1], re.IGNORECASE)
            )
            bare = _UNQUOTED if whole else _BARE
            end = _value_end(text, start, bare)
        if authorization and start < end and text[start] not in "\"'":
            scheme = text[start:end]
            if _SCHEME.fullmatch(scheme):
                extra = end
                while extra < len(text) and text[extra] in " \t":
                    extra += 1
                parameter = _TOKEN_FIELD.match(text, extra)
                if scheme.lower() == "mediabrowser" and parameter is not None:
                    extra = parameter.end()
                end = max(end, _value_end(text, extra))
                if scheme.lower() == "digest":
                    line = text.find("\n", end)
                    line = len(text) if line < 0 else line - (text[line - 1] == "\r")
                    end = max(end, line)
        consumed = end
        value = text[start:end]
        if not _unquote(value) or _PROTECTED.fullmatch(_unquote(value)):
            continue
        replacement = transform(match[0], value)
        if replacement is not None:
            shown = f'["{replacement}"]' if array is not None else _quoted(value, replacement)
            out.extend((text[previous:start], shown))
            previous = end
    out.append(text[previous:])
    return "".join(out)


def _userinfo(text: str, replace: Replacer) -> str:
    out: list[str] = []
    previous = 0
    for match in _USERINFO.finditer(text):
        start = match.start()
        while start > 0 and text[start - 1] in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-":
            start -= 1
        if _SCHEME.fullmatch(text[start:match.start()]) is None:
            continue
        authority = _AUTHORITY.match(text, match.end())
        if authority is None:
            continue
        at = text.rfind("@", authority.start(), authority.end())
        if at > match.end() and _PROTECTED.fullmatch(text[match.end():at]) is None:
            out.extend((text[previous:match.end()], replace("userinfo", text[match.end():at])))
            previous = at
    out.append(text[previous:])
    return "".join(out)


def _credentials(text: str, replace: Replacer) -> str:
    text = _curl(text, replace)
    text = _values(text, _AUTH, lambda _head, value: replace("auth", value), authorization=True)
    text = _values(text, _COOKIE, lambda _head, value: replace("auth", value), header=True)
    text = _userinfo(text, replace)
    def query(chunk: str) -> str:
        out: list[str] = []
        previous = 0
        for match in _QUERY.finditer(chunk):
            if match.start() < previous or _QUERY_SECRET.search(unquote(match[1])) is None:
                continue
            value = _QUERY_VALUE.match(chunk, match.end())
            if value is not None and _PROTECTED.fullmatch(value[0]) is None:
                out.extend((chunk[previous:match.end()], replace("query", value[0])))
                previous = value.end()
        out.append(chunk[previous:])
        return "".join(out)
    text = query(text)
    text = _WEBHOOK.sub(lambda match: match[1] + replace("token", match[2]), text)
    text = _INTERACTION.sub(lambda match: match[1] + match[2] + replace("token", match[3]), text)
    text = _GITHUB.sub(lambda match: replace("token", match[0]), text)
    def discord(match: re.Match[str]) -> str:
        try:
            identity = base64.b64decode(match[1] + "=" * (-len(match[1]) % 4), altchars=b"-_", validate=True)
        except binascii.Error:
            return match[0]
        return replace("token", match[0]) if identity.isdigit() else match[0]
    text = _DISCORD.sub(discord, text)
    return _values(text, _ASSIGN, lambda _head, value: replace("assignment", value))


def credentials(text: str, replace: Replacer | None = None) -> str:
    if replace is None:
        replace = lambda category, _value: "[token]" if category == "token" else "[redacted]"
    return _credentials(text, replace)


class Scrubber:
    def __init__(self, terms: Sequence[str] = ()):
        if any(not term for term in terms):
            raise ValueError("extra terms must not be empty")
        self.terms = sorted(set(terms), key=lambda term: (-len(term), term))
        self.counts: Counter[str] = Counter()
        self.identities: dict[str, dict[str, str]] = {}

    def _secret(self, category: str, value: str) -> str:
        self.counts[category] += 1
        return "[token]" if category == "token" else "[redacted]"

    def _identity(self, category: str, value: str) -> str:
        self.counts[category] += 1
        known = self.identities.setdefault(category, {})
        if value not in known:
            known[value] = f"<{category}-{len(known) + 1}>"
        return known[value]

    def _ids(self, text: str) -> str:
        def assignment(head: str, value: str) -> str | None:
            if _SNOW.fullmatch(_unquote(value)):
                return self._identity("id", _unquote(value))
            return None
        text = _values(text, _ASSIGN, assignment, ids=True)
        text = _LINK.sub(lambda match: _ID_VALUE.sub(
            lambda value: self._identity("id", value[0]), match[0]), text)
        def redact(match: re.Match[str]) -> str:
            return match[1] + self._identity("id", match[2]) + (match[3] if match.re.groups == 3 else "")
        for pattern in (_CONTEXT_ID, _ROUTE_ID, _MENTION_ID, _AUDIT_ID):
            text = pattern.sub(redact, text)
        return text

    def _ip(self, match: re.Match[str]) -> str:
        raw = match[0].rstrip(".")
        suffix, prefix = match[0][len(raw):], ""
        if raw.endswith(":") and not raw.endswith("::"):
            raw, suffix = raw[:-1], ":" + suffix
        if "." not in raw and ":" not in raw:
            return match[0]
        label, separator, tail = raw.partition(":")
        if separator and label and label[0].isalpha() \
                and any(character not in "abcdefABCDEF0123456789" for character in label):
            prefix, raw = label + ":", tail
        if raw.count(":") == 1 and "." in raw:
            address, _, port = raw.partition(":")
            if port.isdigit():
                raw, suffix = address, ":" + port + suffix
        try:
            parsed = ipaddress.ip_address(raw)
        except ValueError:
            return match[0]
        effective: ipaddress.IPv4Address | ipaddress.IPv6Address = \
            (parsed.ipv4_mapped or parsed) if isinstance(parsed, ipaddress.IPv6Address) else parsed
        if effective.is_loopback or isinstance(effective, ipaddress.IPv4Address) and int(effective) == 0:
            return match[0]
        return prefix + self._identity("ip", str(effective)) + suffix

    def _terms(self, text: str) -> str:
        # ponytail: one str.find pass per term, O(terms x input)
        covered = bytearray(len(text))
        for term in self.terms:
            index, done = text.find(term), 0
            while index >= 0:
                start, done = max(index, done), index + len(term)
                covered[start:done] = b"\x01" * (done - start)
                index = text.find(term, index + 1)
        out: list[str] = []
        previous = 0
        for run in re.finditer(rb"\x01+", covered):
            out.extend((text[previous:run.start()], self._identity("term", text[run.start():run.end()])))
            previous = run.end()
        out.append(text[previous:])
        return "".join(out)

    def scrub(self, text: str) -> str:
        text = credentials(_SGR.sub("", text), self._secret)
        text = _protected(text, self._ids)
        text = _protected(text, lambda chunk: _IP.sub(self._ip, chunk))
        text = _protected(text, lambda chunk: _MAC.sub(
            lambda match: self._identity("mac", match[0].lower().replace("-", ":")), chunk))
        text = _protected(text, lambda chunk: _EMAIL.sub(lambda match: self._identity("email", match[0]), chunk))
        return _protected(text, self._terms) if self.terms else text


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Remove credentials and private identifiers from saved logs")
    parser.add_argument("--term", action="append", default=[])
    parser.add_argument("files", nargs="*")
    args = parser.parse_intermixed_args(argv)
    if any(not term for term in args.term):
        parser.error("--term must not be empty")
    if not args.files and sys.argv[0] == "-":
        parser.error("filenames are required when stdin contains the Python script")
    scrubber = Scrubber(args.term)
    result = 0
    for path in args.files or [None]:
        try:
            with open(path, "rb") if path is not None else nullcontext(sys.stdin.buffer) as source:
                for raw in source:
                    text = raw.decode("utf-8", "surrogateescape")
                    sys.stdout.buffer.write(scrubber.scrub(text).encode("utf-8", "surrogateescape"))
        except OSError:
            name = os.path.basename(path) if path is not None else "stdin"
            print(f"Could not read {name!r}.", file=sys.stderr)
            result = 2
            break
    for category in CATEGORIES:
        print(f"{category}: {scrubber.counts[category]}", file=sys.stderr)
    print("Read the result before you share it.", file=sys.stderr)
    print("Other hostnames, usernames and paths need --term or manual review.", file=sys.stderr)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
