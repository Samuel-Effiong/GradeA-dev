"""Word equations (Office Math, OMML) as LaTeX, for lesson upload (owner
2026-12-02 5A; SM ruling A, 2026-12-03).

mammoth has no equation support, so text_extract turns each m:oMath into
LaTeX first and puts it in the text the way AI lessons store math ($...$
inline, $$...$$ display). latex_math.word_equation turns it back into an
equation on Word export.

`equation_latex` walks the elements below and returns None for anything it
does not know; the caller then keeps `equation_text`, the equation's own
characters, so nothing is lost. Microsoft's OMML2MML.XSL is not ours to ship,
so this is a small walk of our own.
"""

import unicodedata

from lxml import etree

M = "http://schemas.openxmlformats.org/officeDocument/2006/math"

#: Deeper nesting than this is not a formula a teacher typed.
MAX_DEPTH = 40


class Unsupported(ValueError):
    """OMML this walk does not know."""


_SYMBOLS = {
    # Greek
    "α": r"\alpha",
    "β": r"\beta",
    "γ": r"\gamma",
    "δ": r"\delta",
    "ε": r"\epsilon",
    "ϵ": r"\epsilon",
    "ζ": r"\zeta",
    "η": r"\eta",
    "θ": r"\theta",
    "ϑ": r"\vartheta",
    "ι": r"\iota",
    "κ": r"\kappa",
    "λ": r"\lambda",
    "μ": r"\mu",
    "ν": r"\nu",
    "ξ": r"\xi",
    "π": r"\pi",
    "ϖ": r"\varpi",
    "ρ": r"\rho",
    "ϱ": r"\varrho",
    "σ": r"\sigma",
    "ς": r"\varsigma",
    "τ": r"\tau",
    "υ": r"\upsilon",
    "φ": r"\phi",
    "ϕ": r"\phi",
    "χ": r"\chi",
    "ψ": r"\psi",
    "ω": r"\omega",
    "Γ": r"\Gamma",
    "Δ": r"\Delta",
    "Θ": r"\Theta",
    "Λ": r"\Lambda",
    "Ξ": r"\Xi",
    "Π": r"\Pi",
    "Σ": r"\Sigma",
    "Υ": r"\Upsilon",
    "Φ": r"\Phi",
    "Ψ": r"\Psi",
    "Ω": r"\Omega",
    # operators and relations
    "×": r"\times",
    "÷": r"\div",
    "±": r"\pm",
    "∓": r"\mp",
    "·": r"\cdot",
    "⋅": r"\cdot",
    "∙": r"\cdot",
    "−": "-",
    "∗": "*",
    "≤": r"\le",
    "≥": r"\ge",
    "≠": r"\ne",
    "≈": r"\approx",
    "≡": r"\equiv",
    "∝": r"\propto",
    "∼": r"\sim",
    "≅": r"\cong",
    "≪": r"\ll",
    "≫": r"\gg",
    "∞": r"\infty",
    "→": r"\to",
    "←": r"\leftarrow",
    "↔": r"\leftrightarrow",
    "⇒": r"\Rightarrow",
    "⇐": r"\Leftarrow",
    "⇔": r"\Leftrightarrow",
    "∈": r"\in",
    "∉": r"\notin",
    "∋": r"\ni",
    "⊂": r"\subset",
    "⊃": r"\supset",
    "⊆": r"\subseteq",
    "⊇": r"\supseteq",
    "∪": r"\cup",
    "∩": r"\cap",
    "∅": r"\emptyset",
    "∀": r"\forall",
    "∃": r"\exists",
    "¬": r"\neg",
    "∧": r"\wedge",
    "∨": r"\vee",
    "∂": r"\partial",
    "∇": r"\nabla",
    "∠": r"\angle",
    "⊥": r"\perp",
    "∥": r"\parallel",
    "△": r"\triangle",
    "…": r"\ldots",
    "⋯": r"\cdots",
    "⋮": r"\vdots",
    "⋱": r"\ddots",
    "°": r"^{\circ}",
    "′": "'",
    "″": "''",
    "ℓ": r"\ell",
    "ℏ": r"\hbar",
    "ℝ": r"\mathbb{R}",
    "ℕ": r"\mathbb{N}",
    "ℤ": r"\mathbb{Z}",
    "ℚ": r"\mathbb{Q}",
    "ℂ": r"\mathbb{C}",
    # LaTeX's own special characters
    "{": r"\{",
    "}": r"\}",
    "%": r"\%",
    "#": r"\#",
    "_": r"\_",
    "$": r"\$",
    "&": r"\&",
    "\\": r"\backslash ",
    "^": r"\hat{}",
    "~": r"\sim",
}
_SUPERSCRIPTS = dict(zip("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-", strict=True))
_SUBSCRIPTS = dict(zip("₀₁₂₃₄₅₆₇₈₉₊₋", "0123456789+-", strict=True))

_NARY = {
    "∑": r"\sum",
    "∏": r"\prod",
    "∐": r"\coprod",
    "∫": r"\int",
    "∬": r"\iint",
    "∭": r"\iiint",
    "∮": r"\oint",
    "⋃": r"\bigcup",
    "⋂": r"\bigcap",
}
_FENCES = {
    "(": "(",
    ")": ")",
    "[": "[",
    "]": "]",
    "{": r"\{",
    "}": r"\}",
    "|": "|",
    "‖": r"\|",
    "⟨": r"\langle",
    "⟩": r"\rangle",
    "〈": r"\langle",
    "〉": r"\rangle",
    "⌊": r"\lfloor",
    "⌋": r"\rfloor",
    "⌈": r"\lceil",
    "⌉": r"\rceil",
    "": ".",
}
_MATRICES = {
    ("(", ")"): "pmatrix",
    ("[", "]"): "bmatrix",
    ("|", "|"): "vmatrix",
    ("{", "}"): "Bmatrix",
    ("‖", "‖"): "Vmatrix",
}
_ACCENTS = {
    "̂": r"\hat",
    "^": r"\hat",
    "̃": r"\tilde",
    "~": r"\tilde",
    "̇": r"\dot",
    "̈": r"\ddot",
    "⃗": r"\vec",
    "→": r"\vec",
    "̄": r"\bar",
    "̅": r"\bar",
    "¯": r"\bar",
    "́": r"\acute",
    "̀": r"\grave",
    "̆": r"\breve",
    "̌": r"\check",
}
_GROUP_CHARS = {
    ("⏟", "bot"): r"\underbrace",
    ("⏞", "top"): r"\overbrace",
    ("⏟", "top"): r"\underbrace",
    ("⏞", "bot"): r"\overbrace",
}
_FUNCTIONS = frozenset(
    "sin cos tan cot sec csc arcsin arccos arctan sinh cosh tanh ln log exp "
    "det gcd deg dim ker arg lim max min sup inf".split()
)
#: Elements that only carry properties or nothing to show.
_SKIP = frozenset({"ctrlPr", "argPr"})
#: Word's bookmarks and proofing marks, which can sit inside an equation.
_MARKERS = frozenset(
    {"bookmarkStart", "bookmarkEnd", "proofErr", "permStart", "permEnd"}
)


def _tag(node):
    return etree.QName(node).localname if isinstance(node.tag, str) else ""


def _is_math(node):
    return isinstance(node.tag, str) and etree.QName(node).namespace == M


def _child(node, name):
    for child in node:
        if _is_math(child) and _tag(child) == name:
            return child
    return None


def _prop(node, prop_name, name, default=None):
    """The m:val of `name` inside the element's m:<prop_name>."""
    properties = _child(node, prop_name)
    found = _child(properties, name) if properties is not None else None
    if found is None:
        return default
    return found.get(f"{{{M}}}val", "on" if default is None else default)


def _on(value):
    return value is not None and value not in ("0", "off", "false")


def _symbol(char):
    if char in _SUPERSCRIPTS:
        return "^{" + _SUPERSCRIPTS[char] + "}"
    if char in _SUBSCRIPTS:
        return "_{" + _SUBSCRIPTS[char] + "}"
    if char in _SYMBOLS:
        value = _SYMBOLS[char]
        return value + " " if value[-1].isalpha() else value
    if 0x1D400 <= ord(char) <= 0x1D7FF:  # math italic and bold letters
        return unicodedata.normalize("NFKC", char)
    return char


def _run(node, aligned):
    text = "".join(t.text or "" for t in node.iter(f"{{{M}}}t"))
    properties = _child(node, "rPr")
    if properties is not None and _child(properties, "nor") is not None:
        # LibreOffice writes operators ("+", "=") as normal text too; a run
        # with no letter is plain math, a worded one stays text.
        if any(char.isalpha() for char in text):
            plain = "".join(c if c not in "{}\\$%#&_^~" else "" for c in text)
            return r"\text{" + plain + "}"
    out = []
    for char in text:
        if char == "&" and aligned:
            out.append("&")
        elif char == " ":
            continue
        else:
            out.append(_symbol(char))
    return "".join(out)


def _group(value):
    return "{" + value + "}"


def _walk(node, depth, aligned=False):
    if depth > MAX_DEPTH:
        raise Unsupported("too deep")
    return "".join(_element(child, depth + 1, aligned) for child in node)


def _part(node, name, depth, aligned=False):
    child = _child(node, name)
    return "" if child is None else _walk(child, depth, aligned)


def _element(node, depth, aligned=False):
    if not isinstance(node.tag, str):  # comments, processing instructions
        return ""
    if not _is_math(node):
        if etree.QName(node).localname in _MARKERS:
            return ""
        raise Unsupported(node.tag)
    kind = _tag(node)
    if kind.endswith("Pr") or kind in _SKIP:
        return ""
    if kind == "r":
        return _run(node, aligned)
    if kind in ("e", "num", "den", "sub", "sup", "deg", "lim", "fName", "oMath"):
        return _walk(node, depth, aligned)
    if kind == "f":
        num, den = _part(node, "num", depth), _part(node, "den", depth)
        style = _prop(node, "fPr", "type", "bar")
        if style == "lin":
            return f"{_group(num)}/{_group(den)}"
        if style == "noBar":
            return "{" + num + r" \atop " + den + "}"
        return r"\frac" + _group(num) + _group(den)
    if kind == "sSup":
        return _part(node, "e", depth) + "^" + _group(_part(node, "sup", depth))
    if kind == "sSub":
        return _part(node, "e", depth) + "_" + _group(_part(node, "sub", depth))
    if kind == "sSubSup":
        return (
            _part(node, "e", depth)
            + "_"
            + _group(_part(node, "sub", depth))
            + "^"
            + _group(_part(node, "sup", depth))
        )
    if kind == "sPre":
        return (
            "{}_"
            + _group(_part(node, "sub", depth))
            + "^"
            + _group(_part(node, "sup", depth))
            + _group(_part(node, "e", depth))
        )
    if kind == "rad":
        degree = _part(node, "deg", depth)
        body = _group(_part(node, "e", depth))
        if _on(_prop(node, "radPr", "degHide")) or not degree:
            return r"\sqrt" + body
        return r"\sqrt[" + degree + "]" + body
    if kind == "nary":
        sign = _prop(node, "naryPr", "chr", "∫")
        if sign not in _NARY:
            raise Unsupported(sign)
        out = _NARY[sign]
        if not _on(_prop(node, "naryPr", "subHide")):
            lower = _part(node, "sub", depth)
            if lower:
                out += "_" + _group(lower)
        if not _on(_prop(node, "naryPr", "supHide")):
            upper = _part(node, "sup", depth)
            if upper:
                out += "^" + _group(upper)
        return out + _group(_part(node, "e", depth))
    if kind == "d":
        opening = _prop(node, "dPr", "begChr", "(")
        closing = _prop(node, "dPr", "endChr", ")")
        separator = _prop(node, "dPr", "sepChr", "|")
        parts = [child for child in node if _is_math(child) and _tag(child) == "e"]
        if (
            len(parts) == 1
            and (opening, closing) in _MATRICES
            and len([c for c in parts[0] if isinstance(c.tag, str)]) == 1
            and _tag(next(c for c in parts[0] if isinstance(c.tag, str))) == "m"
        ):
            name = _MATRICES[(opening, closing)]
            body = _matrix_rows(
                next(c for c in parts[0] if isinstance(c.tag, str)), depth
            )
            return r"\begin{" + name + "}" + body + r"\end{" + name + "}"
        if opening not in _FENCES or closing not in _FENCES:
            raise Unsupported(opening + closing)
        if separator not in _FENCES:
            raise Unsupported(separator)
        middle = (r"\middle" + _FENCES[separator]) if separator else ""
        inner = middle.join(_walk(part, depth) for part in parts)
        return r"\left" + _FENCES[opening] + inner + r"\right" + _FENCES[closing]
    if kind == "m":
        return r"\begin{matrix}" + _matrix_rows(node, depth) + r"\end{matrix}"
    if kind == "eqArr":
        rows = [
            _walk(child, depth, aligned=True)
            for child in node
            if _is_math(child) and _tag(child) == "e"
        ]
        return r"\begin{aligned}" + r"\\".join(rows) + r"\end{aligned}"
    if kind == "func":
        name = _part(node, "fName", depth)
        if name in _FUNCTIONS:
            name = "\\" + name
        elif name.isalpha():
            name = r"\operatorname{" + name + "}"
        return name + _group(_part(node, "e", depth))
    if kind == "limLow":
        base = _part(node, "e", depth)
        limit = _group(_part(node, "lim", depth))
        if base in _FUNCTIONS:
            return "\\" + base + "_" + limit
        return r"\underset" + limit + _group(base)
    if kind == "limUpp":
        base = _part(node, "e", depth)
        return r"\overset" + _group(_part(node, "lim", depth)) + _group(base)
    if kind == "acc":
        mark = _prop(node, "accPr", "chr", "̂")
        if mark not in _ACCENTS:
            raise Unsupported(mark)
        return _ACCENTS[mark] + _group(_part(node, "e", depth))
    if kind == "bar":
        position = _prop(node, "barPr", "pos", "bot")
        command = r"\overline" if position == "top" else r"\underline"
        return command + _group(_part(node, "e", depth))
    if kind == "groupChr":
        mark = _prop(node, "groupChrPr", "chr", "⏟")
        position = _prop(node, "groupChrPr", "pos", "bot")
        group = _GROUP_CHARS.get((mark, position))
        if group is None:
            raise Unsupported(mark)
        return group + _group(_part(node, "e", depth))
    if kind == "borderBox":
        return r"\boxed" + _group(_part(node, "e", depth))
    if kind in ("box", "phant"):
        return _part(node, "e", depth)
    raise Unsupported(kind)


def _matrix_rows(node, depth):
    rows = []
    for row in node:
        if _is_math(row) and _tag(row) == "mr":
            cells = [
                _walk(cell, depth)
                for cell in row
                if _is_math(cell) and _tag(cell) == "e"
            ]
            rows.append("&".join(cells))
    if not rows:
        raise Unsupported("empty matrix")
    return r"\\".join(rows)


def equation_latex(element):
    """LaTeX for one m:oMath, or None when it holds something this walk
    does not know (or nothing at all)."""
    try:
        latex = _walk(element, 0).strip()
    except (Unsupported, RecursionError):
        return None
    return latex or None


def equation_text(element):
    """The equation's own characters (its m:t runs), the fallback."""
    return "".join(t.text or "" for t in element.iter(f"{{{M}}}t"))
