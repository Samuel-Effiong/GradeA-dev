"""Cleans a dashboard chat reply before anyone sees it (Epic H slice 1).

The model is asked for safe markup, not made to send it, and text it read (a
student's paper, a course name) can ask it for something else: an image whose
address carries a grade out, a link, a script. So the server cleans every
reply, in AIProcessor.custom_ai_prompt, the one place all four chats go
through, and again when the history is read, so a reply saved before this
module is clean on screen without its row being rewritten.

Two formats, because the prompts ask for two:

* HTML (teacher, school admin): bleach keeps the formatting tags the prompts
  allow, with no attributes at all.
* Markdown (super admin, beta analytics): raw HTML goes the same way, and the
  rest is NOT escaped, or "R&D > 5" and "> quote" would be damaged.

In both, links and images keep only their words, and a web address in the text
becomes LINK_REMOVED. An email address stays: teachers have them on screen.

A reply that is already clean comes out exactly as it went in.
"""

import html
import re

import bleach

from ai_processor.models import AssistantType
from assignments.prosemirror_converter import strip_raw_text_elements

#: Approved by the owner, 2026-12-31. The only copy of this text.
LINK_REMOVED = "[link removed]"

#: The tags the HTML prompts allow, and four more plain ones they do not name.
ALLOWED_TAGS = frozenset(
    "div p h1 h2 h3 h4 h5 h6 ul ol li strong em b i"
    " table thead tbody tr td th br span".split()
)
_NAMES = "|".join(sorted(ALLOWED_TAGS))
#: An allowed tag with nothing in it but its name: the only markup let out.
_BARE = re.compile(rf"(</?(?:{_NAMES})\s*/?>)", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Markdown's raw HTML, as strictly as Markdown reads it: "a<b and c > d" is
# text, not a <b> tag, and must not lose its words. Whatever _TAG does not take
# out, _OPENING escapes, so no "<" that could start a tag is ever left.
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG = re.compile(
    r"<(/?)([A-Za-z][A-Za-z0-9]*)"
    r"((?:\s+[A-Za-z_:][\w:.\-]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`]+))?)*)"
    r"\s*/?>"
)
_OPENING = re.compile(rf"<(?=[A-Za-z/!?])(?!/?(?:{_NAMES})\s*/?>)", re.IGNORECASE)
_AUTOLINK = re.compile(r"<[a-z][a-z0-9+.\-]{1,31}:[^<>\s]*>", re.IGNORECASE)

#: [words](target) and ![words](target), one level of parentheses in it.
_LINK = re.compile(r"!?\[([^\[\]]*)\]\([^()<>]*(?:\([^()<>]*\)[^()<>]*)*\)")
_MAX_NESTED_LINKS = 5

_ADDRESS = re.compile(
    r"(?:"
    r"\b[a-z][a-z0-9+.\-]{1,31}://"
    r"|(?<![\w:/])//(?=[\w\-]+\.)"
    r"|(?<![\w.\-])www\."
    r"|\b(?:mailto|javascript|vbscript):"
    r"|\bhttps?:(?=[^\s<>\"'`|])"  # a browser reads "http:a.co" as http://a.co
    r"|\bdata:[a-z]+/"
    # A bare domain is an address only with a path, so "Amazon.com" in an
    # assignment's title stays; on its own it is not clickable or loaded.
    r"|(?<![\w@.\-])(?:[a-z0-9\-]{1,63}\.){1,6}"
    r"(?:com|net|org|edu|gov|io|co|dev|app|ai|info|biz|xyz|site|online|me|us|uk|link|page)/"
    r")[^\s<>\"'`|]*",
    re.IGNORECASE,
)
#: Entities that can spell part of an address; the other named ones cannot.
_ENTITY = re.compile(
    r"&(?:#[0-9]{1,7}|#x[0-9a-f]{1,6}|colon|sol|period);", re.IGNORECASE
)
#: No match: no address either. A page of history is mostly such replies.
_MAYBE_ADDRESS = re.compile(
    r"//|www\.|https?:|mailto:|script:|data:|\.[a-z]{2,6}/|&(?:#|colon|sol|period)",
    re.IGNORECASE,
)


def clean_chat_reply(text, assistant_type):
    """`text` with nothing in it that runs, loads or leads anywhere.
    `assistant_type` (AssistantType) says which format the chat answers in."""
    if not isinstance(text, str) or not text:
        return text
    text = strip_raw_text_elements(_CONTROL.sub("", text))
    if assistant_type == AssistantType.SUPER_ADMIN_ANALYTICS:
        text = _clean_markdown(text)
    else:
        text = _clean_html(text)
    text = _remove_links(text)
    if not _MAYBE_ADDRESS.search(_BARE.sub(" ", text)):
        return text
    # LINK_REMOVED has brackets of its own: "[link removed]: /x" would say where
    # every other "[link removed]" leads.
    return _part_brackets(
        "".join(
            part if _BARE.fullmatch(part) else _remove_addresses(part)
            for part in _BARE.split(text)
        )
    )


def _clean_html(text):
    if "<" not in _BARE.sub("", text):
        return text  # only bare allowed tags: nothing to take out
    # bleach.clean builds a new Cleaner per call; a shared one is not
    # thread-safe (H-191).
    return bleach.clean(text, tags=ALLOWED_TAGS, attributes={}, strip=True)


def _clean_markdown(text):
    if "-->" in text:  # without one the pattern reads to the end every time
        text = _COMMENT.sub("", text)
    text = _AUTOLINK.sub(LINK_REMOVED, text)
    text = _TAG.sub(_bare_or_nothing, text)
    return _OPENING.sub("&lt;", text)


def _bare_or_nothing(match):
    slash, name, attributes = match.groups()
    if attributes and "=" not in attributes:
        return match.group()  # "a<b is >": words, for _OPENING to escape
    if name.lower() not in ALLOWED_TAGS:
        return ""
    return match.group() if _BARE.fullmatch(match.group()) else f"<{slash}{name}>"


def _remove_links(text):
    for _ in range(_MAX_NESTED_LINKS):
        text, found = _LINK.subn(r"\1", text)
        if not found:
            break
    return _part_brackets(text)


def _part_brackets(text):
    """Whatever _LINK did not follow (a target over two lines, odd brackets, a
    reference such as "[x]: /pixel") stops being a link once a space parts its
    brackets from what follows."""
    return text.replace("](", "] (").replace("]:", "] :")


def _remove_addresses(text):
    return _ADDRESS.sub(_address_removed, _ENTITY.sub(_plain_character, text))


def _plain_character(match):
    """An entity standing for a letter, digit or part of an address reads as
    that character ("https&#58;//"); every other one ("&lt;") stays."""
    seen = html.unescape(match.group())
    return seen if len(seen) == 1 and (seen.isalnum() or seen in ":/.-") else match[0]


def _address_removed(match):
    """The address goes; the punctuation that ends the sentence stays."""
    address = match.group()
    end = len(address)
    while end:
        last = address[end - 1]
        open_to_close = {")": "(", "]": "["}
        if last in ".,;:!?*_~" or (
            last in open_to_close
            and address.count(last, 0, end) > address.count(open_to_close[last], 0, end)
        ):
            end -= 1
        else:
            break
    return LINK_REMOVED + address[end:]
