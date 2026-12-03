"""The plain text of a ProseMirror document (search, retrieval, limits)."""

from . import latex_math

#: Nodes whose text ends a line: each starts on a new line in the result.
_BLOCKS = frozenset(
    {
        "paragraph",
        "heading",
        "blockquote",
        "code_block",
        "codeBlock",
        "list_item",
        "listItem",
        "table_row",
        "tableRow",
        "horizontal_rule",
        "horizontalRule",
    }
)
_CELLS = frozenset({"table_cell", "tableCell", "table_header", "tableHeader"})
_BREAKS = frozenset({"hard_break", "hardBreak"})


def document_text(document):
    """Every text node in order; blocks on their own lines, table cells
    separated by a tab. Unknown nodes are walked, never refused (the shape
    is checked by the caller)."""
    lines = []
    current = []

    def end_line():
        if current:
            lines.append("".join(current).strip())
            current.clear()

    def walk(node, depth=0):
        if not isinstance(node, dict) or depth > 100:
            return
        kind = node.get("type")
        if kind == "text":
            text = node.get("text")
            if isinstance(text, str):
                current.append(text)
            return
        if kind in _BREAKS:
            end_line()
            return
        kind = latex_math.NODE_ALIASES.get(str(kind), kind)
        if kind in latex_math.NODES:
            latex = latex_math.node_latex(node)
            if latex and kind == latex_math.DISPLAY:
                end_line()
                current.append(f"$${latex}$$")
                end_line()
            elif latex:
                current.append(f"${latex}$")
            return
        if kind in _BLOCKS:
            end_line()
        children = node.get("content")
        if isinstance(children, list):
            for index, child in enumerate(children):
                walk(child, depth + 1)
                if isinstance(child, dict) and child.get("type") in _CELLS:
                    if index < len(children) - 1:
                        current.append("\t")
        if kind in _BLOCKS:
            end_line()

    walk(document)
    end_line()
    return "\n".join(line for line in lines if line)
