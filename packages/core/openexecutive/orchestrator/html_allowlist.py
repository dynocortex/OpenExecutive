"""Which HTML may carry the AI line under it (``orchestrator.disclosure``).

The line is appended after the body, so whatever the body leaves open, or
styles, could hide it. Rather than a list of what hides text, this is a list
of what is known to show text as text; anything else is refused, and the
send or event with it (``mcp_gateway``). Nothing is stripped or rewritten.

One pass reads tags and attributes the way a browser's tokenizer does
(``_tokens``); what it can't place for sure is refused. A second keeps a
stack of open elements (``_Tree``): everything the body opens must be closed,
in order, apart from void tags and the end tags HTML lets you leave out where
something else ends the element, so nothing the body opens reaches the line
except ``html`` and ``body``, whose styles are held tighter.

``refusal`` returns what was refused in a few words, for the composer, or
``None``. ``description=True`` is a Google event description: plain text that
Google may show as HTML, with a plain line after it, so it is held stricter
and lets addresses, links and short words in angle brackets through as text.
"""
from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

# A body over this, with the line, is refused: Gmail cuts a message at about
# 102 KB, which would put the line behind "View entire message".
MAX_HTML_BYTES = 90 * 1024
# Room left for the line itself when the limit is checked before it's added.
_LINE_ROOM = 1024

_SPACE = "\t\n\f\r "
_QUOTES = "\"'"

def _names(text: str) -> frozenset[str]:
    return frozenset(text.split())


TAGS = _names(
    "a abbr b big blockquote body br caption center cite code col colgroup dd del div dl dt em font "
    "h1 h2 h3 h4 h5 h6 head hr html i img ins li meta ol p pre q s small span strike strong sub sup "
    "table tbody td tfoot th thead tr tt u ul"
)
VOID = frozenset({"br", "hr", "img", "col", "meta"})
# A start tag of one of these closes an open p (in mail; see _Tree.start).
_CLOSES_P = _names("p div table ul ol dl blockquote pre hr h1 h2 h3 h4 h5 h6 center")
_TABLE_SECTIONS = frozenset({"thead", "tbody", "tfoot"})
_BLOCK_ENDS = _names(
    "blockquote center div dl ol ul pre h1 h2 h3 h4 h5 h6 li dd dt td th tr table thead tbody tfoot caption colgroup"
)

ATTRIBUTES = _names(
    "align alt bgcolor border cellpadding cellspacing color colspan dir face height href lang rowspan "
    "size src style valign width"
)

# The HTML standard's element index and its obsolete elements, plus svg, math
# and the elements Chrome treats as its own. In a Google description a word in
# angle brackets that isn't one of these is text; one that is follows the rules.
ELEMENT_NAMES = _names(
    "a abbr address area article aside audio b base bdi bdo blockquote body br button canvas "
    "caption cite code col colgroup data datalist dd del details dfn dialog div dl dt em embed "
    "fieldset figcaption figure footer form h1 h2 h3 h4 h5 h6 head header hgroup hr html i iframe "
    "img input ins kbd label legend li link main map mark menu meta meter nav noscript object ol "
    "optgroup option output p param picture pre progress q rp rt ruby s samp script search section "
    "select slot small source span strong style sub summary sup table tbody td template textarea "
    "tfoot th thead time title tr track u ul var video wbr "
    # obsolete
    "acronym applet basefont bgsound big blink center dir font frame frameset image isindex keygen "
    "listing marquee menuitem multicol nextid nobr noembed noframes plaintext rb rtc spacer strike "
    "tt xmp "
    # not HTML, but read as their own by a browser
    "svg math fencedframe geolocation install usermedia permission selectedcontent attachment model portal"
)

_COLOUR_NAMES = _names(
    "black white red green blue gray grey silver maroon purple fuchsia lime olive yellow navy teal "
    "aqua orange darkgray darkgrey lightgray lightgrey dimgray dimgrey darkblue darkred darkgreen "
    "brown"
)
_HEX = re.compile(r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})")
_RGB = re.compile(r"rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)", re.IGNORECASE)
_NUMBER = re.compile(r"(\d+(?:\.\d+)?|\.\d+)")
_LENGTH = re.compile(r"(\d+(?:\.\d+)?|\.\d+)(px|pt|em|%)?", re.IGNORECASE)
_FONT_NAME = re.compile(r"""[A-Za-z0-9][A-Za-z0-9 \-]*|"[A-Za-z0-9 \-]+"|'[A-Za-z0-9 \-]+'""")
_STYLE_FORBIDDEN = re.compile(r"/\*|\\|!|url\(|expression\(|var\(|@|<", re.IGNORECASE)
_PROPERTY = re.compile(r"[A-Za-z-]+")

# Google description shapes, matched whole from "<" to ">": text, not tags.
_ADDRESS = re.compile(r"<[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+>")
_LINK = re.compile(r"<https?://[^\s\x00-\x1f\x7f\"'=<>`]+>", re.IGNORECASE)
_WORD = re.compile(r"<([A-Za-z0-9\-]{1,30})>")
_HIDING_SEGMENTS = frozenset({"hidden", "popover", "inert"})


class Refused(Exception):
    """What was refused, in a few words for the composer."""


@dataclass
class _Tag:
    name: str
    end: bool
    attrs: list[tuple[str, str]] = field(default_factory=list)
    seen: set[str] = field(default_factory=set)


def _ascii_letter(ch: str) -> bool:
    return ch.isascii() and ch.isalpha()


_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _lower(name: str) -> str:
    """As a browser lowercases tag and attribute names: ASCII letters only."""
    return name.translate(_ASCII_LOWER)


def _google_text(text: str, i: int) -> int:
    """At a "<" in a description: the end of an address, link or short word
    there, matched whole, or -1."""
    for shape in (_ADDRESS, _LINK):
        m = shape.match(text, i)
        if m:
            if shape is _LINK and any(
                seg.lower() in _HIDING_SEGMENTS for seg in m.group(0)[1:-1].split("/")
            ):
                raise Refused("a link whose path could hide what follows")
            return m.end()
    m = _WORD.match(text, i)
    if m and m.group(1).lower() not in ELEMENT_NAMES:
        return m.end()
    return -1


def _tokens(text: str, *, description: bool, own: tuple[str, ...]) -> Iterator[_Tag | str]:
    """Tags, own-block markers (``"\\0own"``) and the doctype (``"\\0doctype"``)
    in ``text``, read as a browser's tokenizer reads them. Text between tags
    isn't yielded. Raises ``Refused`` for whatever it can't place for sure."""
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch != "<" or i + 1 >= n:
            i += 1
            continue
        for block in own:
            if block and text.startswith(block, i):
                yield "\0own"
                i += len(block)
                break
        else:
            nxt = text[i + 1]
            if description:
                end = _google_text(text, i)
                if end >= 0:
                    i = end
                    continue
            if nxt == "!":
                if text[i : i + 9].lower() != "<!doctype":
                    raise Refused("a comment or <! markup")
                close = text.find(">", i)
                if close < 0:
                    raise Refused("a doctype left open")
                yield "\0doctype"
                i = close + 1
            elif nxt == "?":
                raise Refused("<? markup")
            elif nxt == "/":
                if i + 2 >= n or not _ascii_letter(text[i + 2]):
                    raise Refused("</ before something other than a tag name")
                tag, i = _read_tag(text, i + 2, end=True)
                yield tag
            elif _ascii_letter(nxt):
                tag, i = _read_tag(text, i + 1, end=False)
                yield tag
            else:
                i += 1  # text to a browser


def _read_tag(text: str, i: int, *, end: bool) -> tuple[_Tag, int]:
    """The tag whose name starts at ``i``, and the index after its ">"."""
    n = len(text)
    start = i
    while i < n and text[i] not in _SPACE and text[i] not in "/>":
        if text[i] in _QUOTES or text[i] in "=<":
            raise Refused("a quote, = or < in a tag name")
        i += 1
    tag = _Tag(_lower(text[start:i]), end)
    while True:
        while i < n and (text[i] in _SPACE or text[i] == "/"):
            i += 1
        if i >= n:
            raise Refused("a tag left open")
        if text[i] == ">":
            return tag, i + 1
        if text[i] in _QUOTES or text[i] in "=<":
            raise Refused("a quote, = or < where a browser could read the tag differently")
        name_start = i
        while i < n and text[i] not in _SPACE and text[i] not in "/>=":
            if text[i] in _QUOTES or text[i] == "<":
                raise Refused("a quote or < in an attribute name")
            i += 1
        name = _lower(text[name_start:i])
        while i < n and text[i] in _SPACE:
            i += 1
        value = ""
        if i < n and text[i] == "=":
            i += 1
            while i < n and text[i] in _SPACE:
                i += 1
            if i >= n:
                raise Refused("a tag left open")
            if text[i] in _QUOTES:
                quote = text[i]
                close = text.find(quote, i + 1)
                if close < 0:
                    raise Refused("an attribute value left open")
                value = text[i + 1 : close]
                i = close + 1
                if i < n and text[i] not in _SPACE and text[i] not in "/>":
                    raise Refused("a quote, = or < where a browser could read the tag differently")
            else:
                if text[i] in "=<`>":
                    raise Refused("a quote, = or < where a browser could read the tag differently")
                value_start = i
                while i < n and text[i] not in _SPACE and text[i] != ">":
                    if text[i] in _QUOTES or text[i] in "=<`":
                        raise Refused("a quote, = or < in an unquoted attribute value")
                    i += 1
                value = text[value_start:i]
        if name in tag.seen:
            raise Refused(f"the attribute {name} given twice")
        tag.seen.add(name)
        tag.attrs.append((name, html.unescape(value)))


def _font_family(value: str) -> bool:
    """A comma list of font names: each part on its own, so no pattern
    backtracks over the whole value."""
    return all(_FONT_NAME.fullmatch(part.strip()) for part in value.split(","))


def _colour(value: str) -> bool:
    value = value.strip()
    if _HEX.fullmatch(value) or value.lower() in _COLOUR_NAMES:
        return True
    m = _RGB.fullmatch(value)
    return m is not None and all(int(g) <= 255 for g in m.groups())


def _length(value: str, *, px: float, em: float, pct: float | None = None, auto: bool = False) -> bool:
    value = value.strip().lower()
    if auto and value == "auto":
        return True
    m = _LENGTH.fullmatch(value)
    if not m:
        return False
    number, unit = float(m.group(1)), (m.group(2) or "").lower()
    if number == 0:
        return True
    if unit == "px":
        return number <= px
    if unit == "em":
        return number <= em
    if unit == "%":
        return pct is not None and number <= pct
    return False


def _box(value: str, *, px: float, em: float, auto: bool) -> bool:
    parts = value.split()
    return 1 <= len(parts) <= 4 and all(_length(p, px=px, em=em, auto=auto) for p in parts)


def _border(value: str) -> bool:
    parts = value.split()
    return 1 <= len(parts) <= 3 and all(
        p.lower() in {"none", "solid", "dashed", "dotted", "double"} or _length(p, px=10, em=0) or _colour(p)
        for p in parts
    )


def _font_size(value: str) -> bool:
    value = value.strip().lower()
    if value in {"small", "medium", "large", "x-large", "xx-large"}:
        return True
    m = _LENGTH.fullmatch(value)
    if not m:
        return False
    number, unit = float(m.group(1)), (m.group(2) or "").lower()
    return (unit == "px" and 10 <= number <= 48) or (unit == "pt" and 8 <= number <= 36)


def _line_height(value: str) -> bool:
    m = _NUMBER.fullmatch(value.strip())
    return m is not None and 1 <= float(m.group(1)) <= 3


def _words(*allowed: str) -> Callable[[str], bool]:
    return lambda value: value.strip().lower() in allowed


_PROPERTIES: dict[str, Callable[[str], bool]] = {
    "color": _colour,
    "background-color": _colour,
    "background": _colour,
    "font-family": _font_family,
    "font-weight": _words("normal", "bold", "bolder", "lighter", *(str(w) for w in range(100, 1000, 100))),
    "font-style": _words("normal", "italic"),
    "text-decoration": _words("none", "underline"),
    "text-align": _words("left", "right", "center", "justify"),
    "vertical-align": _words("top", "middle", "bottom", "baseline"),
    "white-space": _words("normal", "nowrap", "pre", "pre-wrap"),
    "border-collapse": _words("collapse", "separate"),
    "font-size": _font_size,
    "line-height": _line_height,
}
for _side in ("", "-top", "-right", "-bottom", "-left"):
    _PROPERTIES[f"margin{_side}"] = lambda v: _box(v, px=40, em=3, auto=True)
    _PROPERTIES[f"padding{_side}"] = lambda v: _box(v, px=40, em=3, auto=False)
    _PROPERTIES[f"border{_side}"] = _border
    _PROPERTIES[f"border{_side}-width"] = lambda v: _box(v, px=10, em=0, auto=False)
    _PROPERTIES[f"border{_side}-style"] = lambda v: all(
        p.lower() in {"none", "solid", "dashed", "dotted", "double"} for p in v.split()
    ) and 1 <= len(v.split()) <= 4
    _PROPERTIES[f"border{_side}-color"] = lambda v: 1 <= len(v.split()) <= 4 and all(_colour(p) for p in v.split())
for _w in ("width", "min-width", "max-width"):
    # px or % only: an em width grows with the font size.
    _PROPERTIES[_w] = lambda v: not v.strip().lower().endswith("em") and _length(v, px=800, em=0, pct=100, auto=True)

# html and body reach the line even when the body closes them.
_ROOT_REFUSED = frozenset({"text-decoration", "width", "min-width", "max-width"})


def _check_style(value: str, *, root: bool) -> None:
    if _STYLE_FORBIDDEN.search(value):
        raise Refused("a style with a comment, escape, !important, url(), var() or @")
    for declaration in value.split(";"):
        if not declaration.strip():
            continue
        prop, colon, val = declaration.partition(":")
        prop, val = _lower(prop.strip()), val.strip()
        if not colon or not _PROPERTY.fullmatch(prop):
            raise Refused("a style that isn't plain property: value pairs")
        rule = _PROPERTIES.get(prop)
        if rule is None or (root and prop in _ROOT_REFUSED):
            raise Refused(f"the style property {prop}")
        if root and (prop.startswith("margin") or prop.startswith("padding")):
            if not _box(val, px=20, em=1.5, auto=prop.startswith("margin")):
                raise Refused(f"the value of {prop} on html or body")
            continue
        if not rule(val):
            raise Refused(f"the value of the style property {prop}")


_ALIGN = {"left", "right", "center", "justify", "top", "middle", "bottom"}
_VALIGN = {"top", "middle", "bottom", "baseline"}


_DIGITS = re.compile(r"[0-9]{1,6}")


def _number_at_most(value: str, limit: int, *, pct: bool = False) -> bool:
    value = value.strip()
    if pct and value.endswith("%"):
        return bool(_DIGITS.fullmatch(value[:-1])) and int(value[:-1]) <= 100
    return bool(_DIGITS.fullmatch(value)) and int(value) <= limit


def _check_attributes(tag: _Tag, *, description: bool) -> None:
    root = tag.name in {"html", "body"}
    if description and root and tag.attrs:
        raise Refused(f"attributes on {tag.name} in a description")
    if tag.name == "meta":
        attrs = {k: v.strip().lower() for k, v in tag.attrs}
        if set(attrs) == {"charset"} and attrs["charset"] == "utf-8":
            return
        if set(attrs) == {"http-equiv", "content"} and attrs["http-equiv"] == "content-type" and re.fullmatch(
            r"text/html;\s*charset=utf-8", attrs["content"]
        ):
            return
        raise Refused("a meta tag other than charset utf-8")
    for name, value in tag.attrs:
        if tag.name == "a" and name == "target":
            if value.strip().lower() != "_blank":
                raise Refused("a link target other than _blank")
            continue
        if tag.name == "a" and name == "rel":
            if not value.split() or any(t.lower() not in {"noopener", "noreferrer", "nofollow"} for t in value.split()):
                raise Refused("a link rel other than noopener, noreferrer or nofollow")
            continue
        if name not in ATTRIBUTES:
            raise Refused(f"the attribute {name}")
        if name == "style":
            if description:
                raise Refused("a style in a description")
            _check_style(value, root=root)
        elif name in {"width", "height"}:
            if root or not _number_at_most(value, 800, pct=True):
                raise Refused(f"the value of {name}")
        elif name == "border":
            if not _number_at_most(value, 10):
                raise Refused("the value of border")
        elif name in {"cellpadding", "cellspacing"}:
            if not _number_at_most(value, 40):
                raise Refused(f"the value of {name}")
        elif name in {"colspan", "rowspan"}:
            if not _number_at_most(value, 50):
                raise Refused(f"the value of {name}")
        elif name in {"bgcolor", "color"}:
            if not _colour(value):
                raise Refused(f"the value of {name}")
        elif name == "size":
            if tag.name != "font" or not _DIGITS.fullmatch(value.strip()) or not 2 <= int(value) <= 6:
                raise Refused("the value of size")
        elif name == "face":
            if not _font_family(value):
                raise Refused("the value of face")
        elif name == "align":
            if value.strip().lower() not in _ALIGN:
                raise Refused("the value of align")
        elif name == "valign":
            if value.strip().lower() not in _VALIGN:
                raise Refused("the value of valign")
        elif name == "dir":
            if root or value.strip().lower() not in {"ltr", "rtl", "auto"}:
                raise Refused("the value of dir")
        elif name == "lang":
            if not re.fullmatch(r"[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*", value.strip()):
                raise Refused("the value of lang")
        elif name == "href":
            if not re.match(r"(?:https?:|mailto:|tel:|#)", value.strip(), re.IGNORECASE):
                raise Refused("a link that isn't http, https, mailto or tel")
        elif name == "src":
            if not re.match(r"(?:https?:|cid:)", value.strip(), re.IGNORECASE):
                raise Refused("an image source that isn't http, https or cid")
        # alt: any text, as a browser shows it only in place of the image.


class _Tree:
    """The stack of open elements, as a browser keeps it for these tags."""

    def __init__(self, *, description: bool) -> None:
        self.open: list[str] = []
        self.description = description
        self.ps = 0  # open p elements, so no step scans the stack

    @property
    def top(self) -> str:
        return self.open[-1] if self.open else ""

    def _push(self, name: str) -> None:
        self.open.append(name)
        self.ps += name == "p"

    def _pop(self) -> None:
        self.ps -= self.open.pop() == "p"

    def _pop_if(self, *names: str) -> None:
        while self.open and self.open[-1] in names:
            self._pop()

    def own_block(self) -> None:
        # Our own block starts with <hr>, which closes an open p, and leaves
        # nothing open.
        self._pop_if("p")

    def start(self, name: str) -> None:
        if name not in TAGS:
            raise Refused(f"the tag {name}")
        if self.description and name == "big":
            raise Refused("big in a description")
        if name == "html":
            if self.open:
                raise Refused("html inside something")
            self._push(name)
            return
        if name == "body":
            self._pop_if("head")
        if name in {"head", "body"}:
            if self.open not in ([], ["html"]):
                raise Refused(f"{name} inside something")
            self._push(name)
            return
        if name == "meta":
            return
        if self.top == "head":
            self._pop()  # anything else ends the head, as in a browser
        if name in _CLOSES_P and self.ps:
            if self.top != "p":
                raise Refused(f"{name} inside an open p with something still open in it")
            if name == "table":
                # Without a doctype a browser keeps the p open around a table.
                raise Refused("a table inside an open p")
            self._pop()
        if name in {"li", "dt", "dd", "td", "th", "tr", "caption", "colgroup", *_TABLE_SECTIONS}:
            self._pop_if("p")  # a browser closes an open p first
        if name == "li":
            self._pop_if("li")
            if self.top not in {"ul", "ol"}:
                raise Refused("li outside ul or ol")
        elif name in {"dt", "dd"}:
            self._pop_if("dt", "dd")
            if self.top != "dl":
                raise Refused(f"{name} outside dl")
        elif name in {"td", "th"}:
            self._pop_if("td", "th")
            if self.top != "tr":
                raise Refused(f"{name} outside tr")
        elif name == "tr":
            self._pop_if("td", "th")
            self._pop_if("tr")
            if self.top not in {"table", *_TABLE_SECTIONS}:
                raise Refused("tr outside table")
        elif name in _TABLE_SECTIONS or name in {"caption", "colgroup"}:
            self._pop_if("td", "th")
            self._pop_if("tr")
            self._pop_if(*_TABLE_SECTIONS, "caption", "colgroup")
            if self.top != "table":
                raise Refused(f"{name} outside table")
        elif name == "col":
            if self.top not in {"table", "colgroup"}:
                raise Refused("col outside table")
        elif self.top in {"table", "tr", "colgroup", *_TABLE_SECTIONS}:
            raise Refused(f"{name} directly inside {self.top}")
        if name not in VOID:
            self._push(name)

    def end(self, name: str) -> None:
        if name not in TAGS or name in VOID:
            raise Refused(f"the end tag {name}")
        if name == "head":
            if self.top == "head":
                self._pop()
            return  # in the body a browser ignores it
        if name in {"html", "body"}:
            return  # a browser closes nothing here: what's open stays open
        if name == "p" and not self.ps:
            return  # a browser makes an empty p: nothing to hide
        if self.top == "p" and name != "p":
            # Only a block's end tag closes a p inside it; a browser ignores
            # an inline element's end tag when a p is in the way.
            if name not in _BLOCK_ENDS:
                raise Refused(f"the end of {name} with a p still open inside it")
            self._pop()
        if name in {"ul", "ol"}:
            self._pop_if("li")
        elif name == "dl":
            self._pop_if("dt", "dd")
        elif name == "tr":
            self._pop_if("td", "th")
        elif name in _TABLE_SECTIONS:
            self._pop_if("td", "th")
            self._pop_if("tr")
        elif name == "table":
            self._pop_if("td", "th")
            self._pop_if("tr")
            self._pop_if(*_TABLE_SECTIONS, "caption", "colgroup")
        if self.top != name:
            raise Refused(f"{self.top or 'nothing'} still open where {name} closes")
        self._pop()

    def finish(self) -> None:
        left = [n for n in self.open if n not in {"html", "body"}]
        if not self.description and left == ["p"]:
            return
        if left:
            raise Refused(f"{left[-1]} left open at the end")


def refusal(text: str, *, description: bool = False, own: tuple[str, ...] = ()) -> str | None:
    """What in ``text`` is refused, in a few words, or ``None`` when the AI
    line can go under it as it is. ``own``: our own line blocks, recognised
    only between tags, where a tag could start."""
    if len(text.encode("utf-8", "surrogatepass")) + _LINE_ROOM > MAX_HTML_BYTES:
        return "a body over 90 KB"
    tree = _Tree(description=description)
    try:
        for token in _tokens(text, description=description, own=own):
            if token == "\0own":
                tree.own_block()
            elif token == "\0doctype":
                continue
            elif isinstance(token, _Tag):
                if token.end:
                    tree.end(token.name)
                else:
                    if token.name not in TAGS:
                        raise Refused(f"the tag {token.name}")
                    _check_attributes(token, description=description)
                    tree.start(token.name)
        tree.finish()
    except Refused as refused:
        return str(refused)
    except Exception:  # noqa: BLE001 - whatever can't be read is refused, with a reason
        return "markup that couldn't be read"
    return None
