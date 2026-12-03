"""LaTeX math in lessons (owner 2026-12-02): find it in text, and turn it
into a Word equation.

`segments` splits text into math and not math. KaTeX's own rule (any two
dollar signs) would typeset "$5 or $6", so a "$" opens math only when the
text up to the next "$" can be a formula; otherwise it stays a dollar sign.

`word_equation` turns one formula into Office Math (editable in Word):
latex2mathml parses the LaTeX, and the small walk below turns the MathML it
emits into Office Math. Anything it does not know returns None and the
caller keeps the LaTeX text, so an export never fails over a formula.
"""

import logging
import re

from latex2mathml.converter import convert
from lxml import etree

logger = logging.getLogger(__name__)

MAX_LATEX_CHARS = 2_000

#: The editor's math nodes; the formula is in attrs.latex.
INLINE = "math_inline"
DISPLAY = "math_display"
NODES = (INLINE, DISPLAY)
NODE_ALIASES = {
    "mathInline": INLINE,
    "inlineMath": INLINE,
    "mathDisplay": DISPLAY,
    "blockMath": DISPLAY,
}


def node_latex(node):
    """The formula a math node holds, or ""."""
    attrs = node.get("attrs")
    latex = attrs.get("latex") if isinstance(attrs, dict) else None
    return latex.strip() if isinstance(latex, str) else ""


# --- finding math --------------------------------------------------------------

_LATEX_TEXT = re.compile(r"\\(?:text|mathrm|operatorname)\s*\{[^{}]*\}|\\[A-Za-z]+")
_WORDS = re.compile(r"(?<![A-Za-z])[A-Za-z]{2,}(?![A-Za-z])")
#: A price cut off by the next "$" ends in one of these ("$5-$6", "$5 ($p$").
_CUT_OFF = tuple("([{-–—/+*=<,:;")


def _unescaped(text, start):
    """The next "$" at or after `start` that no backslash escapes, or -1."""
    at = start
    while at < len(text):
        if text[at] == "\\":
            at += 2
            continue
        if text[at] == "$":
            return at
        at += 1
    return -1


def _is_inline(body, after):
    if not body.strip() or body != body.strip() or "\n" in body:
        return False
    if after.isdigit():  # "$5/$6"
        return False
    if body[0].isdigit():  # a price, unless it reads as a formula
        if body.endswith(_CUT_OFF):
            return False
        if len(_WORDS.findall(_LATEX_TEXT.sub(" ", body))) >= 2:
            return False
    return True


def segments(text):
    """[(kind, value)], kind "text", "inline" or "display"; math values come
    without their dollar signs."""
    found = []
    plain = []

    def add(kind, value):
        if plain:
            found.append(("text", "".join(plain)))
            plain.clear()
        found.append((kind, value))

    at = 0
    while at < len(text):
        if text[at] == "\\":
            plain.append(text[at : at + 2])
            at += 2
            continue
        if text[at] != "$":
            plain.append(text[at])
            at += 1
            continue
        if text.startswith("$$", at):
            end = text.find("$$", at + 2)
            if end > 0 and text[at + 2 : end].strip():
                add("display", text[at + 2 : end].strip())
                at = end + 2
            else:
                plain.append("$$")
                at += 2
            continue
        end = _unescaped(text, at + 1)
        if end > 0 and _is_inline(text[at + 1 : end], text[end + 1 : end + 2]):
            add("inline", text[at + 1 : end])
            at = end + 1
        else:
            plain.append("$")
            at += 1
    if plain:
        found.append(("text", "".join(plain)))
    return found


# --- Word equations -------------------------------------------------------------

_M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_NARY = frozenset("∫∬∭∮∑∏∐⋃⋂")
_INTEGRALS = frozenset("∫∬∭∮")
_RELATIONS = frozenset("=<>≤≥≠≈≡→⇒⟹∼≅")
_LIMITS = frozenset({"lim", "max", "min", "sup", "inf", "limsup", "liminf"})
_FUNCTIONS = _LIMITS | frozenset(
    "sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh "
    "ln log exp det gcd deg dim ker arg".split()
)
#: What latex2mathml puts over a letter -> Word's combining accent.
_ACCENTS = {
    "→": "\u20d7",
    "^": "\u0302",
    "ˆ": "\u0302",
    "~": "\u0303",
    "˜": "\u0303",
    "˙": "\u0307",
    "¨": "\u0308",
}
_BARS = frozenset("¯‾―_")
_OPENERS = frozenset("([{|‖⌊⌈⟨")
_ALIGNED = re.compile(r"\\(begin|end)\{(?:aligned|split)\}")


class _Unsupported(ValueError):
    """MathML this walk does not know."""


def _el(tag, *children, **attrs):
    element = etree.Element(f"{{{_M}}}{tag}", nsmap={"m": _M, "w": _W})
    for name, value in attrs.items():
        element.set(f"{{{_M}}}{name}", value)
    for child in children:
        element.append(child)
    return element


def _run(text, style=None):
    """One run of math; `style` is an Office Math m:sty value, or "nor" for
    words, which Word then keeps as normal text."""
    run = _el("r")
    if style:
        kind = _el("nor") if style == "nor" else _el("sty", val=style)
        run.append(_el("rPr", kind))
    properties = etree.SubElement(run, f"{{{_W}}}rPr")
    fonts = etree.SubElement(properties, f"{{{_W}}}rFonts")
    for name in ("ascii", "hAnsi"):
        fonts.set(f"{{{_W}}}{name}", "Cambria Math")
    body = _el("t")
    body.text = text
    body.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    run.append(body)
    return run


def _tag(node):
    return etree.QName(node).localname


def _text(node):
    return "".join(node.itertext()).strip()


def _base(node):
    """The operator a script hangs on, or the node itself."""
    while _tag(node) in (
        "msub",
        "msup",
        "msubsup",
        "munder",
        "mover",
        "munderover",
    ) or (_tag(node) == "mrow" and len(node) == 1):
        node = node[0]
    return node


def _base_text(node):
    base = _base(node)
    return _text(base) if _tag(base) in ("mi", "mo", "mtext") else ""


def _flat(nodes):
    """Siblings with plain grouping rows opened up."""
    out = []
    for node in nodes:
        if _tag(node) in ("mrow", "mstyle", "mpadded", "math"):
            out += _flat(node)
        else:
            out.append(node)
    return out


def _close(nodes, at):
    """The index of the fence closing the one opened at `at`, or None when
    `at` does not open one."""
    node = nodes[at]
    if _tag(node) != "mo":
        return None
    if node.get("form") == "prefix":
        depth = 0
        for index in range(at, len(nodes)):
            form = nodes[index].get("form") if _tag(nodes[index]) == "mo" else None
            depth += (form == "prefix") - (form == "postfix")
            if depth == 0:
                return index
        return len(nodes)
    if _text(node) in _OPENERS and at + 1 < len(nodes):
        if _tag(nodes[at + 1]) == "mtable":
            return at + 2
    return None


def _argument_end(nodes, at):
    """Where the argument of the function at `at` ends: a limit takes all up
    to a relation, sin and the like the next item (none before a bracket,
    which is spaced well as it is)."""
    end = at + 1
    if _base_text(nodes[at]) in _LIMITS:
        while end < len(nodes) and _text(nodes[end]) not in _RELATIONS:
            end += 1
        return end
    if end < len(nodes) and _tag(nodes[end]) == "mspace":
        end += 1
    if end < len(nodes) and (
        _tag(nodes[end]) != "mo" and _base_text(nodes[end]) not in _FUNCTIONS
    ):
        return end + 1
    return at + 1


def _row(nodes):
    nodes = _flat(nodes)
    out = []
    at = 0
    while at < len(nodes):
        node = nodes[at]
        end = _close(nodes, at)
        if end is not None:
            closing = _text(nodes[end]) if end < len(nodes) else ""
            out.append(
                _el(
                    "d",
                    _el(
                        "dPr",
                        _el("begChr", val=_text(node)),
                        _el("endChr", val=closing),
                    ),
                    _el("e", *_row(nodes[at + 1 : end])),
                )
            )
            at = end + 1
            continue
        if _base_text(node) in _NARY:
            end = at + 1
            while end < len(nodes) and _text(nodes[end]) not in _RELATIONS:
                end += 1
            out.append(_nary(node, _row(nodes[at + 1 : end])))
            at = end
            continue
        name = _base_text(node)
        end = _argument_end(nodes, at) if name in _FUNCTIONS else at + 1
        if end > at + 1:
            argument = _el("e", *_row(nodes[at + 1 : end]))
            out.append(_el("func", _el("fName", *_node(node)), argument))
        else:
            out += _node(node)
        at = end
    return out


def _nary(node, body):
    lower = upper = None
    kind = _tag(node)
    if kind in ("msub", "munder"):
        lower = node[1]
    elif kind in ("msup", "mover"):
        upper = node[1]
    elif kind in ("msubsup", "munderover"):
        lower, upper = node[1], node[2]
    elif kind != "mo":
        raise _Unsupported(kind)
    sign = _base_text(node)
    properties = _el(
        "naryPr",
        _el("chr", val=sign),
        _el("limLoc", val="subSup" if sign in _INTEGRALS else "undOvr"),
    )
    if lower is None:
        properties.append(_el("subHide", val="1"))
    if upper is None:
        properties.append(_el("supHide", val="1"))
    return _el(
        "nary",
        properties,
        _el("sub", *([] if lower is None else _row([lower]))),
        _el("sup", *([] if upper is None else _row([upper]))),
        _el("e", *body),
    )


def _over(node):
    mark = _text(node[1])
    base = _el("e", *_row([node[0]]))
    if mark in _BARS:
        return _el("bar", _el("barPr", _el("pos", val="top")), base)
    if mark in _ACCENTS and len(_text(node[0])) == 1:
        return _el("acc", _el("accPr", _el("chr", val=_ACCENTS[mark])), base)
    return _el("limUpp", base, _el("lim", *_row([node[1]])))


def _table(node):
    rows = [
        [_el("e", *_row(list(cell))) for cell in row if _tag(cell) == "mtd"]
        for row in node
        if _tag(row) == "mtr"
    ]
    width = max((len(row) for row in rows), default=0)
    if not width:
        raise _Unsupported("empty table")
    named = (node.get("columnalign") or "").split()
    columns = _el("mcs")
    for index in range(width):
        side = named[index % len(named)] if named else "center"
        columns.append(
            _el("mc", _el("mcPr", _el("count", val="1"), _el("mcJc", val=side)))
        )
    matrix = _el("m", _el("mPr", columns))
    for row in rows:
        row += [_el("e") for _ in range(width - len(row))]
        matrix.append(_el("mr", *row))
    return matrix


def _leaf(node):
    kind = _tag(node)
    value = "".join(node.itertext())
    if "\\" in value:  # a command latex2mathml did not know
        raise _Unsupported(value)
    if not value:
        return []
    variant = node.get("mathvariant") or ""
    if "bold" in variant:
        return [_run(value, "b")]
    if kind == "mtext":
        return [_run(value, "nor")]
    if len(value) > 1 or variant == "normal":
        return [_run(value, "p")]
    return [_run(value)]


def _node(node):
    """The Office Math elements for one MathML element."""
    kind = _tag(node)
    if kind in ("mi", "mn", "mo", "mtext"):
        return _leaf(node)
    if kind == "mspace":
        if node.get("linebreak"):
            raise _Unsupported("line break")
        return [] if (node.get("width") or "").startswith("-") else [_run("\u2009")]
    if kind == "mtable":
        return [_table(node)]
    if kind == "mover":
        return [_over(node)]
    if kind == "menclose" and node.get("notation") == "box":
        return [_el("borderBox", _el("e", *_row(list(node))))]
    if kind == "msqrt":
        hide = _el("radPr", _el("degHide", val="1"))
        return [_el("rad", hide, _el("deg"), _el("e", *_row(list(node))))]
    if kind not in (
        "mfrac",
        "mroot",
        "msub",
        "msup",
        "msubsup",
        "munder",
        "munderover",
    ):
        raise _Unsupported(kind)
    parts = [_row([child]) for child in node]
    if kind == "mfrac":
        fraction = _el("f")
        if (node.get("linethickness") or "").startswith("0"):
            fraction.append(_el("fPr", _el("type", val="noBar")))
        fraction.extend([_el("num", *parts[0]), _el("den", *parts[1])])
        return [fraction]
    if kind == "mroot":
        return [_el("rad", _el("deg", *parts[1]), _el("e", *parts[0]))]
    if kind == "munder" and _text(node[1]) in _BARS:
        position = _el("barPr", _el("pos", val="bot"))
        return [_el("bar", position, _el("e", *parts[0]))]
    if kind == "munder" or (kind == "msub" and _base_text(node) in _LIMITS):
        return [_el("limLow", _el("e", *parts[0]), _el("lim", *parts[1]))]
    if kind == "munderover":
        upper = _el("limUpp", _el("e", *parts[0]), _el("lim", *parts[2]))
        return [_el("limLow", _el("e", upper), _el("lim", *parts[1]))]
    if kind == "msub":
        return [_el("sSub", _el("e", *parts[0]), _el("sub", *parts[1]))]
    if kind == "msup":
        return [_el("sSup", _el("e", *parts[0]), _el("sup", *parts[1]))]
    return [
        _el(
            "sSubSup",
            _el("e", *parts[0]),
            _el("sub", *parts[1]),
            _el("sup", *parts[2]),
        )
    ]


def word_equation(latex, display=False):
    """An m:oMath (m:oMathPara when `display`) for `latex`, or None."""
    if not latex.strip() or len(latex) > MAX_LATEX_CHARS:
        return None
    try:
        mathml = convert(_ALIGNED.sub(r"\\\1{align*}", latex))
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        tree = etree.fromstring(mathml.encode(), parser)
        side = "left" if "{cases}" in latex else "right left"
        if "{cases}" in latex or "{align" in latex or "{split}" in latex:
            for table in tree.iter("{*}mtable"):
                table.set("columnalign", side)
        equation = _el("oMath", *_row([tree]))
    except Exception as exc:  # whatever is wrong, the LaTeX text stays
        logger.info("A lesson formula stays LaTeX in Word: %s", type(exc).__name__)
        return None
    if not len(equation):
        return None
    return _el("oMathPara", equation) if display else equation
