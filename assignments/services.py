import base64
import logging
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any, Dict
from urllib.parse import urlparse

import bleach
from django.core.files.uploadedfile import SimpleUploadedFile, UploadedFile
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape as escape_html
from django.utils.html import strip_tags
from lxml import html as lxml_html
from PIL import Image
from PIL.Image import DecompressionBombError

from ai_processor.services import (
    PDFEmptyError,
    PDFNotAPdfError,
    PDFService,
    PDFTooManyPagesError,
    PDFUnreadableError,
    ai_processor,
)
from ai_processor.tools import (
    IMAGE_COMPRESSION_HARD_CAP_BYTES,
    ImageCompressionError,
    compress_image_for_upload,
    encode_image,
)
from assignments.exceptions import (
    AssignmentExtractionFailedError,
    FileNotAPdfError,
    FileTooLargeError,
    FileTypeUnsupportedError,
    FileUnreadableError,
    SubmissionEmptyError,
)
from assignments.prosemirror_converter import (
    html_to_prosemirror_json,
    html_to_prosemirror_text,
    strip_control_chars,
    strip_raw_text_elements,
)
from AutoGrader import word_files
from AutoGrader.image_formats import _ALLOWED_PILLOW_NAMES
from AutoGrader.reason_codes import ACCEPTED_FILE_TYPES_WITHOUT_WORD
from AutoGrader.uploads import file_name_of, human_size
from billing.holds import metered_unit
from students.task_tracking import (
    ensure_task_not_cancelled,
    lock_processing_task_for_final_save,
    metered_task_id,
)

logger = logging.getLogger(__name__)

# AI-generated content is untrusted input. It's only ever supposed to use
# plain formatting markup (see the "HTML Must Be Clean" rules in
# ai_processor/ASSIGNMENT_GENERATION_PROMPT_6.txt) - that's an instruction
# to the model, not an enforced boundary, so every AI-supplied HTML field
# is run through this allowlist before it's stored or rendered. No links,
# images, scripts, or style/event attributes are permitted: those aren't
# needed for assignment text and are the tags/attributes that make markup
# executable.
AI_HTML_ALLOWED_TAGS = [
    "p",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "strong",
    "em",
    "b",
    "i",
    "u",
    "sub",
    "sup",
    "ul",
    "ol",
    "li",
    "table",
    "thead",
    "tbody",
    "tr",
    "td",
    "th",
    "code",
    "pre",
    "span",
    "br",
    "hr",
    "blockquote",
]


def _allow_math_block_class(tag, name, value):
    return name == "class" and value == "math-block"


AI_HTML_ALLOWED_ATTRIBUTES: Dict[str, Any] = {
    "td": ["colspan", "rowspan"],
    "th": ["colspan", "rowspan"],
    "span": _allow_math_block_class,
}


def points_text(printed) -> str:
    """ "1 point" for a value that is exactly 1 (1, 1.0, Decimal("1.00"),
    "1"), else "{value} points" (0, 0.5, "N/A", empty and anything
    unreadable keep what was printed). Decided from the value that is
    printed (owner, 2026-11-12)."""
    try:
        if Decimal(str(printed).strip()) == 1:
            return "1 point"
    except (InvalidOperation, ValueError):
        pass
    return f"{printed} points"


def _none_default(value, default):
    """
    Coalesce to `default` on None only - never on another falsy value like 0,
    False, or "".

    `dict.get(key, default)` only substitutes when `key` is absent; it passes
    an explicit `None` straight through. That distinction matters here because
    several of the fields read by format_assignment_standard_html come from
    columns that are null=True (Assignment.title/.instructions/.total_points/
    .questions) or from AI extraction, which can emit an explicit `null` for
    an optional field - so `None` is exactly as live as a missing key. Using
    `value or default` instead would be wrong in the other direction: it would
    replace a legitimate `0` (e.g. a 0-point rubric level) with the default.
    """
    return default if value is None else value


def _list_or_empty(value, field_name):
    """
    `_none_default` to [], then coerce a non-list survivor (e.g. AI extraction
    returning a string where a list was expected) to [] as well, logging
    once so the malformed shape is visible without failing the document.
    """
    value = _none_default(value, [])
    if not isinstance(value, list):
        logger.warning(
            "format_assignment_standard_html: '%s' was %r, not a list; "
            "treating as empty.",
            field_name,
            type(value).__name__,
        )
        return []
    return value


# Matches a letter option-marker the AI may already have baked into the option
# text ("A) ...", "A. ...", "(A) ...") so it can be stripped before we prepend
# our own generated letter - otherwise the rendered option shows the letter
# twice ("A. A) ...").
_OPTION_LETTER_PREFIX_RE = re.compile(r"^\s*(?:\([A-Za-z]\)|[A-Za-z][.)])\s*")


def _strip_leading_option_letter(text):
    """
    Strip any pre-existing "A)"/"A."/"(A)" marker(s) from AI-supplied option
    text. Loops rather than a single substitution: option text has been seen
    with the marker baked in more than once (e.g. after an edit round-trips
    the assignment through AI re-extraction on top of already-rendered
    content), and leaving even one copy behind still doubles up against the
    letter this module generates and prepends itself.
    """
    if not isinstance(text, str):
        return text
    while True:
        stripped = _OPTION_LETTER_PREFIX_RE.sub("", text, count=1)
        if stripped == text:
            return stripped
        text = stripped


def _strip_html_from_title(value):
    """
    Reduce `title` to plain text.

    AI extraction wraps the title in heading/paragraph tags meant for the
    rich editor/PDF body (format_assignment_standard_html re-wraps a plain
    title in its own <h1> for that rendering). `title` itself is read
    verbatim in plain-text contexts - notification emails, PDF
    headers/filenames, list views - so raw markup must never reach it,
    regardless of which write path (DRF serializer, AI extraction task,
    admin, shell) produced it.
    """
    if not isinstance(value, str) or not value:
        return value
    return re.sub(r"\s+", " ", strip_tags(value)).strip()


#: Human labels for the question types printed into the teacher-facing
#: document heading. Keyed by the UPPERCASED stored value, because
#: format_assignment_standard_html normalises `question_type` with .upper()
#: before looking it up (extracted assignments have been seen carrying
#: "Essay" and "short-answer" alike).
#:
#: HYBRID is deliberately absent: it is an ASSIGNMENT-level type, never a
#: question-level one (see AssignmentTypes vs QuestionSerializer's
#: ALLOWED_QUESTION_TYPES), so a question carrying it is malformed and gets
#: no label rather than a misleading one. An unrecognised value likewise
#: yields "" and the heading renders exactly as it did before.
QUESTION_TYPE_LABELS = {
    "OBJECTIVE": "Multiple Choice",
    "ESSAY": "Essay",
    "SHORT-ANSWER": "Short Answer",
}

#: Ceiling on an uploaded image's DECODED size, checked from the header
#: before any pixels are allocated. AutoGrader/uploads.py caps the encoded
#: bytes (MAX_UPLOAD_FILE_SIZE_MB), which a compressed "decompression bomb" slips straight
#: through - a 400 KB PNG can declare a raster of billions of pixels.
#:
#: 50 MP is far above any real scan (a 600-dpi A4 page is ~35 MP) and far
#: below what would threaten a worker's memory: at 4 bytes per pixel this
#: bounds one decode at roughly 200 MB.
MAX_IMAGE_PIXELS = 50_000_000


def _declared_type(uploaded_file):
    """How to name an unsupported file's type to its owner: its extension
    ("TXT"), else the type the client declared, else "unknown"."""
    name = file_name_of(uploaded_file)
    stem, dot, extension = name.rpartition(".")
    if dot and stem and extension and len(extension) <= 10:
        return extension.upper()
    return str(uploaded_file.content_type or "unknown")


def _too_many_pixels(file_name, size=None):
    """FILE_TOO_LARGE by pixels; `size` is (width, height). Pillow refuses a
    decompression bomb before it reports dimensions, so the message then
    states the bound it exceeded and `actual` is left out of params."""
    params = {"file_name": file_name, "limit": MAX_IMAGE_PIXELS, "dimension": "pixels"}
    display = {"limit": f"{MAX_IMAGE_PIXELS / 1_000_000:g} MP"}
    if size is None:
        # Unknown, so absent from params rather than a made-up number.
        bomb = Image.MAX_IMAGE_PIXELS
        display["actual"] = (
            f"over {2 * bomb / 1_000_000:g} MP" if bomb else "too large to decode"
        )
    else:
        width, height = size
        params["actual"] = width * height
        display["actual"] = f"{width}x{height} px"
    return FileTooLargeError(params=params, display=display)


def _too_large_after_compression(file_name, error):
    """FILE_TOO_LARGE for an image no compression brings under the cap."""
    smallest = error.smallest_bytes
    # `limit` is always present (the FILE_TOO_LARGE contract): the cap the
    # compressor enforces, even if a raiser left it off the error.
    cap = error.cap_bytes or IMAGE_COMPRESSION_HARD_CAP_BYTES
    params = {"file_name": file_name, "limit": int(cap), "dimension": "bytes"}
    display = {
        "actual": (
            f"{human_size(smallest)} even after compression"
            if smallest
            else "too large even after compression"
        ),
        "limit": human_size(cap),
    }
    # `actual` only when known; an unknown size is absent, never invented.
    if smallest:
        params["actual"] = int(smallest)
    return FileTooLargeError(params=params, display=display)


def _option_letter(index: int) -> str:
    """A, B, C, ... Z, then falls back to a 1-based number past 26 options."""
    return chr(65 + index) if index < 26 else str(index + 1)


def _render_lettered_option_html(letter: str, sanitized_option_html: str) -> str:
    """
    Merge a "<strong>A. </strong>" marker into the FRONT of the option's own
    leading paragraph, rather than wrapping the option in a second, outer
    <p>.

    The AI sometimes returns a bare-text option ("A) $x=5$") and sometimes a
    fully <p>-wrapped one ("<p>Evaporation</p>", confirmed against a live
    generation call) - both need the same visible result. Wrapping either
    form in an outer `<p><strong>A. </strong>{option}</p>` is fine for the
    bare-text case, but for the pre-wrapped case it nests a <p> inside a
    <p>, which is invalid HTML: the parser that turns this into ProseMirror
    JSON auto-closes the outer <p> as soon as it meets the inner one,
    splitting the letter and the option's actual text into two separate,
    disconnected paragraphs - the option renders with no visible text next
    to its own letter.
    """
    if not sanitized_option_html.strip():
        return f"<p><strong>{letter}. </strong></p>"

    fragment = lxml_html.fromstring(f"<div>{sanitized_option_html}</div>")
    marker = lxml_html.fromstring(f"<strong>{letter}. </strong>")
    children = list(fragment)

    if children and children[0].tag == "p":
        target = children[0]
        marker.tail = target.text or ""
        target.text = None
        target.insert(0, marker)
    else:
        # No wrapping <p> at all (bare text and/or inline tags only) - build
        # one, with the marker leading whatever text/elements came first.
        target = lxml_html.fromstring("<p></p>")
        marker.tail = fragment.text or ""
        target.append(marker)
        for child in children:
            target.append(child)
        fragment = lxml_html.fromstring("<div></div>")
        fragment.append(target)
        children = [target]

    return "".join(lxml_html.tostring(child, encoding="unicode") for child in children)


def lock_placeholder_assignment_for_cleanup(assignment_id):
    """
    Lock and return an assignment that a cancelled create/upload task left
    behind, or None if it is missing or has already received submissions
    (in which case it is real work and must survive the cancellation).

    Must be called inside a transaction: the row lock is what stops a
    submission from landing between this check and the caller's delete.
    This is the assignments app's side of
    students.task_tracking.cleanup_cancelled_task_artifacts - the students
    app owns the tracked task, this app owns the assignment row.
    """
    from assignments.models import Assignment

    assignment = Assignment.objects.select_for_update().filter(id=assignment_id).first()
    if assignment is None or assignment.submissions.exists():
        return None
    return assignment


def _parse_due_date(due_date):
    """
    Render `due_date` as "Month DD, YYYY", or None if absent/unparsable.

    A malformed due_date (wrong type, or a string fromisoformat rejects) is
    logged and treated as absent rather than raising - assignment generation
    sits downstream of a billed AI call, and a due-date typo should not fail
    the entire document.
    """
    if not due_date:
        return None
    try:
        return datetime.fromisoformat(str(due_date).replace("Z", "+00:00")).strftime(
            "%B %d, %Y"
        )
    except (ValueError, TypeError, OverflowError):
        logger.warning(
            "format_assignment_standard_html: unparsable due_date %r; omitting.",
            due_date,
        )
        return None


# The only keys an AI extraction or generation response may contribute to an
# Assignment - exactly the content contract in
# ASSIGNMENT_EXTRACTION_PROMPT_4_PROSE.txt,
# ASSIGNMENT_EXTRACTION_PROMPT_FROM_UPLOADS_HTML_2.txt and
# ASSIGNMENT_GENERATION_RESPONSE_SCHEMA.
#
# The AI's JSON used to be passed whole into AssignmentSerializer, whose
# writable fields include course, teacher, status, due_date and
# auto_grade_on_due_date. Extraction runs on free-form json_object output,
# so text in an uploaded document could steer the model into emitting, say,
# "status": "PUBLISHED" or "teacher": "<uuid>" and have it saved (H-18).
# Everything the server sets (course, raw_input, timestamps) is added
# AFTER this filter, from trusted values.
AI_ASSIGNMENT_CONTENT_FIELDS = frozenset(
    {
        "title",
        "instructions",
        "total_points",
        "question_count",
        "assignment_type",
        "questions",
        "potential_issues",
        "self_assessment",
        "extraction_confidence",
    }
)


def get_student_assignment_status(assignment, submission):
    """One of "SUBMITTED", "GRADED", "OVERDUE", "NOT SUBMITTED" for a
    student's view of one assignment.

    Whether a submission EXISTS is checked first, independent of publish
    state - `assignments/serializers.py`'s `get_status` used to check
    `submission and not submission.graded_at` for the SUBMITTED case, so a
    submission graded but not yet released (`is_published=False`) fell
    through to OVERDUE/NOT SUBMITTED instead. A submission's existence, not
    its publish state, is what makes a student "done"; publish state only
    decides whether they get to see a grade for it yet.
    """
    if submission is not None:
        if submission.graded_at and submission.is_published:
            return "GRADED"
        return "SUBMITTED"
    if assignment.due_date and assignment.due_date < timezone.now():
        return "OVERDUE"
    return "NOT SUBMITTED"


def ai_assignment_content_only(ai_output):
    """`ai_output` reduced to AI_ASSIGNMENT_CONTENT_FIELDS."""
    return {
        key: value
        for key, value in ai_output.items()
        if key in AI_ASSIGNMENT_CONTENT_FIELDS
    }


def raise_typed_extraction_failure(exc, *, upload):
    """For typed text, turn an unclassified extraction fault into
    ASSIGNMENT_EXTRACTION_FAILED (owner 2026-12-03, "proper format"). A
    refusal that already has its own answer (a coded error, credits, plan,
    a cancelled task, an API error) and every upload fault are left as they
    are; the caller re-raises them."""
    from rest_framework.exceptions import APIException

    from AutoGrader.reason_codes import CodedError
    from billing.access_control import AIFeatureNotAvailableError
    from billing.errors import InsufficientCreditsError
    from students.exceptions import TaskCancelledError

    if upload or isinstance(
        exc,
        (
            CodedError,
            InsufficientCreditsError,
            AIFeatureNotAvailableError,
            TaskCancelledError,
            APIException,
        ),
    ):
        return
    logger.warning("Typed extraction failed: %s", type(exc).__name__)
    raise AssignmentExtractionFailedError() from exc


TYPE_AND_POINTS_SETTLED = (
    "Assignment type and points settled: user=%s type=%s->%s total=%s->%s"
)


def settle_type_and_points(assignment_questions):
    """Make an extraction reply's assignment_type, total_points and
    question_count agree with its questions (owner 2026-12-03, ruling 2A).

    The model sometimes states ESSAY or OBJECTIVE over questions of mixed
    types; the serializer refuses that, and the save failed after the paid
    call (QA, beta tasks e8fafa00 and f005e5c1). Mixed types make the
    assignment HYBRID; one type that differs from the stated one replaces
    it; a question with no question_type does not count. total_points is
    the sum of the question points (the model proposes points when the
    document gives none, and the teacher can edit them) when every question
    has numeric points and the sum is a whole number, which the integer
    field needs; otherwise the stated total is kept. Called right after
    ai_assignment_content_only."""
    questions = assignment_questions.get("questions")
    if not isinstance(questions, list) or not questions:
        return assignment_questions

    types = {
        q.get("question_type")
        for q in questions
        if isinstance(q, dict) and q.get("question_type")
    }
    stated = assignment_questions.get("assignment_type")
    if types and stated != "HYBRID" and types != {stated}:
        assignment_questions["assignment_type"] = (
            "HYBRID" if len(types) > 1 else next(iter(types))
        )

    points: list[float] = [
        q["points"]
        for q in questions
        if isinstance(q, dict)
        and isinstance(q.get("points"), (int, float))
        and not isinstance(q.get("points"), bool)
    ]
    total = sum(points)
    # Only a full set of question points replaces the stated total: a sum
    # over some of the questions is not the assignment's total.
    if len(points) == len(questions) and total > 0 and total == int(total):
        assignment_questions["total_points"] = int(total)
    assignment_questions["question_count"] = len(questions)
    return assignment_questions


# H-158. Grading pairs a question with the student's answer BY its
# `question_number`, so the numbers of an assignment must be distinct. The
# prompts ask the model for 1, 2, 3 ...; both chunked extraction paths
# re-index their merged questions so; the single-call extraction and the
# generation took the model's word. Every AI path now numbers the
# questions in the order the model gave them, before the document is built
# and before the serializer.
#
# The model's own numbers are the only trace of how the paper itself
# numbers its questions. On the extraction paths they are kept, as text of
# bounded length, in `ai_raw_payload` under MODEL_QUESTION_NUMBERS (new
# number -> the model's number). `ai_raw_payload` is write-only: no
# serializer sends it. Never put the key in a generated draft's snapshot,
# which IS sent to the client.
MODEL_QUESTION_NUMBERS = "model_question_numbers"
MODEL_QUESTION_NUMBER_MAX_LENGTH = 32
MODEL_QUESTION_NUMBER_MAX_DIGITS = 9
QUESTION_NUMBERS_PUT_IN_ORDER = (
    "Question numbers put in order: user=%s path=%s questions=%s changed=%s"
)


def _positive_integer(value):
    """The positive integer a question number stands for, or None: an
    integer (not a bool) of 1 or more, or a string of ASCII digits that
    reads as one. `2.0`, `"2a"`, `0`, `-2`, true and null are not."""
    if type(value) is int:
        return value if value >= 1 else None
    # At most nine digits: a longer string is no question number, and Python
    # refuses int() of one of more than 4300 digits (ValueError), which
    # would fail the save after the paid call.
    if (
        isinstance(value, str)
        and len(value) <= MODEL_QUESTION_NUMBER_MAX_DIGITS
        and value.isascii()
        and value.isdecimal()
    ):
        return int(value) if int(value) >= 1 else None
    return None


def number_questions_in_order(questions) -> tuple:
    """`questions` numbered 1..N in the order given, WHEN THEIR NUMBERS ARE
    NOT ALREADY DISTINCT POSITIVE INTEGERS (Senior Manager, 2026-10-07,
    after Verifier 2's question: a paper numbered 5 to 10 keeps its numbers,
    and answer extraction relabels the model's answers to them, which works
    today). A repeat anywhere, or a number that is not a positive integer,
    numbers the whole list.

    Returns (the list, the model's own numbers by the number each question
    now has, how many numbers changed). The input is not changed: one
    caller passes a stored draft snapshot. An entry that is not an object
    is left where it is and takes no number (the serializer refuses it). A
    value that is not a list is returned as it is.
    """
    if not isinstance(questions, list):
        return questions, {}, 0
    kept_numbers = [
        _positive_integer(entry.get("question_number"))
        for entry in questions
        if isinstance(entry, dict)
    ]
    if (
        kept_numbers
        and None not in kept_numbers
        and len(set(kept_numbers)) == len(kept_numbers)
    ):
        return (
            list(questions),
            {
                str(number): str(entry["question_number"])[
                    :MODEL_QUESTION_NUMBER_MAX_LENGTH
                ]
                for number, entry in zip(
                    kept_numbers,
                    (e for e in questions if isinstance(e, dict)),
                    strict=True,
                )
            },
            0,
        )
    numbered: list = []
    model_numbers: dict = {}
    changed = 0
    position = 0
    for entry in questions:
        if not isinstance(entry, dict):
            numbered.append(entry)
            continue
        position += 1
        was = entry.get("question_number")
        model_numbers[str(position)] = (
            None if was is None else str(was)[:MODEL_QUESTION_NUMBER_MAX_LENGTH]
        )
        # `type(...) is int`: True equals 1 and 2.0 equals 2, and neither
        # is the integer the serializer and grading expect.
        if not (type(was) is int and was == position):
            changed += 1
        numbered.append({**entry, "question_number": position})
    return numbered, model_numbers, changed


class AssignmentProcessingService:
    IMAGE_FORMATS = ["image/jpeg", "image/png", "image/gif", "image/webp"]
    PDF_FORMAT = "application/pdf"

    @classmethod
    def _compress_uploaded_image(cls, uploaded_file) -> bytes:
        """
        Decode and compress one uploaded image, refusing anything that is
        not really a decodable image of a sane size.

        `uploaded_file.content_type` is the CLIENT'S claim - it comes
        straight off the multipart Content-Type header and is trivially
        forged - so it selects which branch to try, never what is trusted.
        Two things previously went wrong once that claim was false:

          * A non-image body labelled "image/png" made Image.open raise
            UnidentifiedImageError, which nothing caught. The caller got a
            500 and a stack trace for what is an ordinary bad request.

          * A "decompression bomb" - a few hundred KB of PNG that decodes
            to gigabytes of pixels - passed the per-file size cap (which
            bounds the ENCODED bytes, not the decoded raster) and was
            handed to Pillow to allocate. Pillow only *warns* between 1x
            and 2x its MAX_IMAGE_PIXELS default, so a single request could
            allocate hundreds of MB on an endpoint that is reachable by
            any authenticated teacher.

        The dimensions are therefore checked from the header BEFORE the
        pixels are decoded, which is the only point at which refusing is
        still cheap.
        """
        file_name = file_name_of(uploaded_file)
        try:
            image = Image.open(
                BytesIO(uploaded_file.read()),
                formats=_ALLOWED_PILLOW_NAMES,
            )
        except DecompressionBombError as exc:
            raise _too_many_pixels(file_name) from exc
        except Exception as exc:
            # UnidentifiedImageError, a truncated file, an OSError from a
            # malformed header - all of them mean the same thing to the
            # caller, and none of them is a server fault.
            raise FileUnreadableError(params={"file_name": file_name}) from exc

        width, height = image.size
        if width * height > MAX_IMAGE_PIXELS:
            raise _too_many_pixels(file_name, (width, height))

        try:
            # Forces the actual decode. Anything that only fails on real
            # pixel data - a truncated body, a corrupt scanline - surfaces
            # here rather than deeper in the AI pipeline.
            image.load()
            return compress_image_for_upload(image)
        except ImageCompressionError as exc:
            raise _too_large_after_compression(file_name, exc) from exc
        except DecompressionBombError as exc:
            raise _too_many_pixels(file_name) from exc
        except Exception as exc:
            raise FileUnreadableError(params={"file_name": file_name}) from exc

    @classmethod
    def prepare_ai_content(cls, uploaded_file, prompt_text: str):
        """The AI message content for one uploaded image or PDF.

        Every refusal is a coded InvalidUploadFileError subclass (FR-A-06
        S6b), checked in this order: the declared type (415), an empty file
        (422), then what reading the bytes finds - unreadable (422), too
        many pages or pixels or too large even compressed (413), no pages
        (422). No library text reaches a message; it stays on __cause__.
        """
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt_text}]
        file_name = file_name_of(uploaded_file)

        if uploaded_file.content_type not in (*cls.IMAGE_FORMATS, cls.PDF_FORMAT):
            # Word (.docx) is decided by its bytes, whatever the declared
            # type (owner 2026-12-17, PLAN §3); anything else that isn't an
            # image or a PDF keeps today's refusal.
            pdf_file = cls._word_as_pdf(uploaded_file, file_name)
            cls._append_pdf_pages(content, pdf_file, file_name)
            return content

        if not uploaded_file.size:
            raise SubmissionEmptyError(params={"file_name": file_name})

        if uploaded_file.content_type in cls.IMAGE_FORMATS:
            compressed_bytes = cls._compress_uploaded_image(uploaded_file)
            base64_data = encode_image(image_byte=compressed_bytes)
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{base64_data}"},
                    "bytes": base64_data,
                }
            )
        elif uploaded_file.content_type == cls.PDF_FORMAT:
            cls._append_pdf_pages(content, uploaded_file, file_name)

        return content

    @classmethod
    def _append_pdf_pages(cls, content, uploaded_file, file_name):
        """Each page of the PDF `uploaded_file` as an image item of
        `content`, or the PDF's coded refusal (today's PDF branch)."""
        # A FRESH PDFService per upload, never the module-level
        # `pdf_service` singleton. That singleton carries the file it is
        # working on as instance state, and both callers of this method
        # are synchronous DRF views running under
        # `gunicorn --worker-class gthread --threads 4` - so two uploads
        # on one worker could interleave as set(A) / set(B) / extract(),
        # and a student would be graded on another student's paper while
        # that paper's contents were stored against this submission.
        # See ai_processor/tests_pdf_service_concurrency.py.
        try:
            images = PDFService(uploaded_file).extract()
        except PDFEmptyError as exc:
            raise SubmissionEmptyError(params={"file_name": file_name}) from exc
        except PDFTooManyPagesError as exc:
            raise FileTooLargeError(
                params={
                    "file_name": file_name,
                    "actual": int(exc.page_count),
                    "limit": int(exc.limit),
                    "dimension": "pages",
                },
                display={
                    "actual": f"{exc.page_count} pages",
                    "limit": f"{exc.limit} pages",
                },
            ) from exc
        except ImageCompressionError as exc:
            raise _too_large_after_compression(file_name, exc) from exc
        except PDFNotAPdfError as exc:
            # Catalogue C (S7d): say it is a photo, not that it's damaged.
            raise FileNotAPdfError(params={"file_name": file_name}) from exc
        except (PDFUnreadableError, ValueError) as exc:
            raise FileUnreadableError(params={"file_name": file_name}) from exc

        for image in images:
            content.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{image}"},
                    "bytes": image,
                }
            )

    @classmethod
    def _word_as_pdf(cls, uploaded_file, file_name):
        """The PDF LibreOffice makes of a Word upload, as an uploaded PDF
        (the original name kept for messages). A file that isn't Word keeps
        today's refusal. PLAN §6: a Word-looking file that isn't a clean
        .docx, or that LibreOffice can't convert, is FILE_UNREADABLE; Word
        switched off or without its sandbox gets today's refusal and list;
        a blank document is an empty submission; no free slot raises
        WordConversionBusy (not the user's fault)."""
        uploaded_file.seek(0)
        data = uploaded_file.read()
        uploaded_file.seek(0)
        declared = uploaded_file.content_type
        unsupported = FileTypeUnsupportedError(
            params={
                "file_name": file_name,
                "detected_type": _declared_type(uploaded_file),
            }
        )
        if not data and word_files.claims_word(file_name, declared):
            raise SubmissionEmptyError(params={"file_name": file_name})
        try:
            is_word = word_files.classify(file_name, declared, data)
        except word_files.WordUnreadable as exc:
            raise FileUnreadableError(params={"file_name": file_name}) from exc
        if not is_word:
            raise unsupported
        if not word_files.has_content(data):
            raise SubmissionEmptyError(params={"file_name": file_name})
        try:
            pdf = word_files.convert_to_pdf(data)
        except word_files.WordUnreadable as exc:
            raise FileUnreadableError(params={"file_name": file_name}) from exc
        except word_files.WordUploadsOff as exc:
            raise FileTypeUnsupportedError(
                params={
                    "file_name": file_name,
                    "detected_type": _declared_type(uploaded_file),
                    "accepted_types": ACCEPTED_FILE_TYPES_WITHOUT_WORD,
                }
            ) from exc
        return SimpleUploadedFile(file_name, pdf, content_type=cls.PDF_FORMAT)

    @classmethod
    def clean_xml_text(cls, value):
        return strip_control_chars(value)

    @classmethod
    def sanitize_ai_html(cls, value):
        """
        Strip AI-generated HTML down to a plain-formatting allowlist.

        The AI is only instructed (not enforced) to emit safe markup, so
        this is the actual security boundary: scripts, event handlers,
        links, images, and inline style/class are dropped rather than
        trusted.
        """
        if not isinstance(value, str) or not value:
            return value

        cleaned = bleach.clean(
            # Raw-text elements are dropped whole first: bleach removes the
            # <script>/<style> tags but keeps their source, which would
            # otherwise surface as visible prose in the rendered assignment.
            strip_raw_text_elements(cls.clean_xml_text(value)),
            tags=AI_HTML_ALLOWED_TAGS,
            attributes=AI_HTML_ALLOWED_ATTRIBUTES,
            protocols=[],
            strip=True,
        )
        return cleaned

    @classmethod
    def sanitize_ai_image_url(cls, value):
        """
        Only allow absolute http(s) image URLs through - anything else
        (javascript:, data:, or a malformed value that could break out of
        the surrounding HTML attribute) is dropped.
        """
        if not isinstance(value, str) or not value.strip():
            return ""

        candidate = value.strip()
        parsed = urlparse(candidate)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return ""

        return candidate

    @classmethod
    def build_async_upload_payload(cls, uploaded_file: UploadedFile) -> dict:
        file_bytes = uploaded_file.read()
        uploaded_file.seek(0)

        return {
            "name": uploaded_file.name,
            "content_type": uploaded_file.content_type,
            "content_b64": base64.b64encode(file_bytes).decode("utf-8"),
        }

    @classmethod
    def rebuild_uploaded_file(cls, payload: dict) -> SimpleUploadedFile:
        file = SimpleUploadedFile(
            name=payload["name"],
            content=base64.b64decode(payload["content_b64"]),
            content_type=payload["content_type"],
        )

        return file

    @classmethod
    def html_to_prosemirror_json(cls, html_string: str) -> dict:
        """
        Convert an HTML string into a ProseMirror document (as a dict).

        Thin delegate to assignments.prosemirror_converter, which owns the
        schema. Prefer html_to_prosemirror_text() when the result is headed
        for a raw_input column - see that method for why.

        Raises:
            ValueError: input is not a non-empty string.
            prosemirror_converter.ProseMirrorConversionError: conversion
                failed. Subclasses RuntimeError, so existing handlers keep
                working.
        """
        return html_to_prosemirror_json(html_string)

    @classmethod
    def html_to_prosemirror_text(cls, html_string: str) -> str:
        """
        Convert an HTML string into a ProseMirror document serialised as JSON.

        This is the correct entry point for anything persisting to a
        `raw_input` column. Both columns are TextFields: assigning the dict
        form lets Django coerce it with str(), which stores a Python repr
        ("{'type': 'doc', ...}") that no JSON parser can read back.
        """
        return html_to_prosemirror_text(html_string)

    @classmethod
    def format_assignment_standard_html(
        cls,
        data: dict,
        include_rubric: bool = True,
        include_document_header: bool = True,
    ) -> str:
        """
        Converts structured assignment data into a globally recognized academic format.
        Preserves ALL HTML and displays questions, rubrics, and model answers professionally.

        Args:
            data: Structured assignment dict with title, instructions, questions, etc.
            include_rubric: When False, rubric tables and model answers are omitted.
                            Use False when generating the student-facing version.
            include_document_header: When False, the title/instructions/meta blocks
                            are omitted and only the questions are rendered. Use False
                            when the caller already renders its own title/instructions
                            (e.g. the PDF download endpoint), so they aren't duplicated.

        Every field read here can legitimately be None, not just absent: the
        Assignment columns this data is built from (title, instructions,
        total_points, questions) are all null=True, and per-question fields
        come from AI extraction, which can emit an explicit `null`. A bare
        `dict.get(key, default)` only substitutes on a *missing* key, so an
        explicit None previously either rendered the literal text "None"
        into a document a student or teacher sees, or crashed the whole
        assignment (e.g. `None.upper()`) - taking down a page that usually
        sits downstream of a billed AI call. Every read below goes through
        `_none_default` instead, and malformed per-item data (a non-dict
        question/rubric entry, a non-list options/rubric, an unparsable
        due_date) is logged and skipped rather than allowed to fail the
        entire document.
        """

        questions = _none_default(data.get("questions"), [])
        if not isinstance(questions, list):
            logger.warning(
                "format_assignment_standard_html: 'questions' was %r, not a "
                "list; treating as empty.",
                type(questions).__name__,
            )
            questions = []

        # Title is always reduced to plain text and re-wrapped in a real <h1>
        # here, rather than trusting whatever markup AI extraction put in
        # `data["title"]` - this is the single choke point every caller
        # (fresh AI drafts, saved Assignment rows alike) renders through, so
        # the title always displays as prominent, first-in-document heading
        # regardless of how it arrived.
        title_plain = _strip_html_from_title(_none_default(data.get("title"), ""))
        title_html = f"<h1>{escape_html(title_plain)}</h1>" if title_plain else ""
        instructions_html = cls.sanitize_ai_html(
            _none_default(data.get("instructions"), "")
        )
        due_date = _parse_due_date(data.get("due_date"))
        total_points = escape_html(str(_none_default(data.get("total_points"), 0)))

        html_output = []

        if include_document_header:
            # Title
            html_output.append(
                f"""
            <div style="text-align:center; margin-bottom:25px;">
                {title_html}
            </div>
            """
            )

            # Instructions
            html_output.append(
                f"""
            <div style="margin-bottom:20px;">
                {instructions_html}
            </div>
            """
            )

            # Meta
            html_output.append(
                f"""
            <div style="margin-bottom:30px;">
                <p><strong>Total Points:</strong> {total_points}</p>
                {"<p><strong>Due Date:</strong> " + due_date + "</p>" if due_date else ""}
            </div>
            """
            )

        # Questions Header
        html_output.append(
            """
        <h2>Assignment Questions</h2>
        <hr>
        """
        )

        # Questions
        for q in questions:
            if not isinstance(q, dict):
                logger.warning(
                    "format_assignment_standard_html: skipping non-dict "
                    "question entry %r.",
                    q,
                )
                continue

            q_no = escape_html(str(_none_default(q.get("question_number"), "")))
            q_points = escape_html(str(_none_default(q.get("points"), "")))
            q_text = cls.sanitize_ai_html(_none_default(q.get("question_text"), ""))
            q_type = str(_none_default(q.get("question_type"), "")).upper()
            options = _list_or_empty(q.get("options"), "options")
            rubric = _list_or_empty(q.get("rubric"), "rubric")
            model_answer = cls.sanitize_ai_html(
                _none_default(q.get("model_answer"), "")
            )
            image_url = cls.sanitize_ai_image_url(q.get("question_image", ""))

            # Question type, printed into the heading on the TEACHER view
            # only. This is the document AI re-extraction reads back (see
            # AssignmentDetailSerializer.get_raw_input: teachers get the
            # full raw_input, students get a rubric-free regeneration), and
            # until it was written here the type existed in the database
            # but appeared NOWHERE in the document - so every edit round
            # trip had to re-derive it from the question's wording.
            #
            # It drifted, measurably: the extraction benchmark
            # (ai_processor/benchmark/extraction_dataset.py) caught
            # SHORT-ANSWER questions coming back as ESSAY on a plain save.
            # That is not cosmetic. The grader marks an ESSAY as one
            # overall judgement of sustained quality and a SHORT-ANSWER
            # against specific required content, so a drifted question is
            # marked by the wrong standard - and AssignmentSerializer's own
            # validate() REJECTS a non-HYBRID assignment whose questions
            # disagree about their type, so the drift can fail a teacher's
            # edit outright.
            #
            # Gated on include_rubric, the same flag that already hides
            # rubrics and model answers: this is marking metadata, and the
            # student's paper is left exactly as it was.
            type_label = QUESTION_TYPE_LABELS.get(q_type, "")
            type_suffix = (
                f" &mdash; {escape_html(type_label)}"
                if include_rubric and type_label
                else ""
            )

            html_output.append(
                f"""
            <div style="margin-bottom:40px;">
                <p><strong>Question {q_no} ({points_text(q_points)}){type_suffix}</strong></p>
                {q_text}
            """
            )

            # Question Image
            if image_url:
                # Built as its own statement, not inlined into the f-string
                # below: the double-quotes around the HTML attributes are
                # deliberate markup, not Python repr formatting, so B907's
                # !r suggestion doesn't apply — but a `# noqa` placed
                # inside a multi-line f-string literal isn't a comment at
                # all, it becomes literal string content and would leak
                # into the rendered HTML. Isolating the tag onto its own
                # line gives the suppression somewhere real to attach.
                img_tag = (
                    f'<img src="{escape_html(image_url)}" '  # noqa: B907
                    f'style="max-width:100%; height:auto;" '
                    f'alt="Question {q_no} image">'
                )
                html_output.append(
                    f"""
                <div style="margin-top:12px; margin-bottom:12px; text-align:center;">
                    {img_tag}
                </div>
                """
                )

            # Objective Options
            #
            # Rendered as lettered paragraphs ("A.", "B.", ...), not a
            # <ul>/<li> list. The bullet-list form is schema-valid and
            # survives conversion fine, but a lettered MCQ reads as answer
            # choices; bullets read as an unordered list of facts. The
            # letter is generated here from the option's position rather
            # than trusted from the AI's own text, because the AI already
            # bakes a marker into that text ("A) ...", "(A) ...", "A. ...")
            # per the extraction/generation prompts - using both would show
            # the letter twice ("A. A) ..."), so the AI's marker is stripped
            # first via _strip_leading_option_letter.
            #
            # The separating space is baked into the <strong> tag's own text
            # ("A. ", not "A." followed by a bare space) rather than left as
            # its own text node. When the option text itself starts with
            # bold content (the AI does emit fully-bolded options), a space
            # sitting *between* two <strong> runs is whitespace ProseMirror's
            # DOMParser treats as insignificant and drops on conversion - the
            # two runs merge into one and the letter and option text collide
            # into "A.Bold option" with no gap. Keeping the space inside the
            # first run's own text survives that merge either way.
            #
            # The marker is merged into the option's own leading paragraph
            # via _render_lettered_option_html rather than wrapped around it
            # - see that function's docstring for why a naive outer <p> is
            # broken for AI options that already arrive <p>-wrapped.
            if q_type == "OBJECTIVE" and options:
                for i, opt in enumerate(options):
                    letter = _option_letter(i)
                    opt_text = _strip_leading_option_letter(_none_default(opt, ""))
                    opt_html = cls.sanitize_ai_html(opt_text)
                    html_output.append(_render_lettered_option_html(letter, opt_html))

            # Rubric (for essay & short answer) — hidden from students
            if include_rubric and rubric:
                html_output.append(
                    """
                <div style="margin-top:15px;">
                    <p><strong>Grading Guide / Rubric:</strong></p>
                    <table border="1" cellpadding="6" cellspacing="0" width="100%" style="border-collapse:collapse;">
                        <thead>
                            <tr>
                                <th align="left">Performance Level</th>
                                <th align="center">Points</th>
                                <th align="left">Criteria</th>
                            </tr>
                        </thead>
                        <tbody>
                """
                )

                for r in rubric:
                    if not isinstance(r, dict):
                        logger.warning(
                            "format_assignment_standard_html: skipping "
                            "non-dict rubric entry %r.",
                            r,
                        )
                        continue

                    level = cls.sanitize_ai_html(
                        str(_none_default(r.get("level"), "")).title()
                    )
                    points = escape_html(str(_none_default(r.get("points"), "")))
                    desc = cls.sanitize_ai_html(_none_default(r.get("description"), ""))

                    html_output.append(
                        f"""
                        <tr>
                            <td>{level}</td>
                            <td align="center">{points}</td>
                            <td>{desc}</td>
                        </tr>
                    """
                    )

                html_output.append(
                    """
                        </tbody>
                    </table>
                </div>
                """
                )

            # Model Answer — hidden from students
            if include_rubric and model_answer:
                html_output.append(
                    f"""
                <div style="margin-top:15px;">
                    <p><strong>Model Answer / Expected Response:</strong></p>
                    <div style="padding-left:15px;">
                        {model_answer}
                    </div>
                </div>
                """
                )

            html_output.append("</div>")

        return "\n".join(html_output)

    @classmethod
    def extract_assignment_data(
        cls,
        user,
        content,
        *,
        assignment=None,
        course=None,
        raw_input=None,
        keep_existing_title=False,
        generate_raw_input=False,
        upload=False,
        processing_task_id=None,
    ) -> dict:

        logger.info(
            "Extracting assignment content for user %s", getattr(user, "id", None)
        )

        ensure_task_not_cancelled(processing_task_id)
        extraction_started_at = timezone.now()
        try:
            ai_output = ai_processor.extract_assignment_with_retry(
                user,
                content,
                max_retries=3,
                upload=upload,
                processing_task_id=processing_task_id,
            )
        except Exception as exc:
            raise_typed_extraction_failure(exc, upload=upload)
            raise
        assignment_questions = ai_assignment_content_only(ai_output)
        extraction_completed_at = timezone.now()
        stated = (
            assignment_questions.get("assignment_type"),
            assignment_questions.get("total_points"),
        )
        settle_type_and_points(assignment_questions)
        settled = (
            assignment_questions.get("assignment_type"),
            assignment_questions.get("total_points"),
        )
        if settled != stated:
            logger.info(
                TYPE_AND_POINTS_SETTLED,
                getattr(user, "id", None),
                stated[0],
                settled[0],
                stated[1],
                settled[1],
            )

        # H-158: before the stored AI copy below, the document and the
        # serializer read the numbers.
        model_numbers: dict = {}
        if "questions" in assignment_questions:
            questions, model_numbers, changed = number_questions_in_order(
                assignment_questions["questions"]
            )
            if changed:
                logger.warning(
                    QUESTION_NUMBERS_PUT_IN_ORDER,
                    getattr(user, "id", None),
                    "extraction",
                    len(model_numbers),
                    changed,
                )
            assignment_questions["questions"] = questions

        if keep_existing_title and assignment and assignment.title:
            assignment_questions["title"] = assignment.title

        assignment_questions["ai_generated"] = False
        assignment_questions["ai_raw_payload"] = {
            "title": (assignment_questions["title"]),
            "instructions": assignment_questions["instructions"],
            "questions": assignment_questions["questions"],
            MODEL_QUESTION_NUMBERS: model_numbers,
        }
        assignment_questions["extraction_started_at"] = extraction_started_at
        assignment_questions["extraction_completed_at"] = extraction_completed_at

        resolved_course = course or (assignment.course if assignment else None)

        if resolved_course is not None:
            assignment_questions["course"] = (
                resolved_course.id
                if hasattr(resolved_course, "id")
                else resolved_course
            )

        if raw_input is not None:
            assignment_questions["raw_input"] = raw_input

        if generate_raw_input:
            ensure_task_not_cancelled(processing_task_id)
            assignment_html = cls.format_assignment_standard_html(assignment_questions)
            assignment_questions["raw_input"] = cls.html_to_prosemirror_text(
                assignment_html
            )

        return assignment_questions

    @classmethod
    def update_assignment_from_extraction(
        cls,
        user,
        assignment,
        content,
        *,
        raw_input=None,
        keep_existing_title=False,
        generate_raw_input=False,
        upload=False,
        processing_task_id=None,
        on_saved=None,
    ):
        """Re-extract `assignment` from `content` and save the result.

        The typed callers (create, create-async, PATCH, update-async) pass
        generate_raw_input=True (owner 2026-12-02, Q1 A): the stored
        document is then the standard one uploads store, rubric included,
        while the AI still reads the teacher's own text. A status the
        teacher asked for before the assignment had questions is applied
        here, once it has them (Q3 = A2, assignments.publishing).

        `on_saved()` runs last in the transaction that saves it: if it
        raises, nothing is saved."""
        from . import pending
        from .duplicates import duplicate_refused
        from .publishing import apply_requested_status
        from .serializers import AssignmentSerializer

        # create-async's assignment is not saved yet (assignments.pending):
        # the save below makes it, and its task succeeds with it.
        is_new = assignment._state.adding
        # Extraction and save are one unit: if either fails, nothing is
        # charged (owner, 2026-12-13; NFR-CRD-04).
        with metered_unit(
            processing_task_id=metered_task_id(processing_task_id),
            reason="assignment extraction failed",
        ):
            assignment_data = cls.extract_assignment_data(
                user,
                content,
                assignment=assignment,
                raw_input=raw_input,
                keep_existing_title=keep_existing_title,
                generate_raw_input=generate_raw_input,
                upload=upload,
                processing_task_id=processing_task_id,
            )

            with transaction.atomic(), duplicate_refused(when=is_new):
                lock_processing_task_for_final_save(processing_task_id)
                if is_new:
                    pending.lock_for_save(
                        assignment, assignment_data, user, processing_task_id
                    )
                serializer = AssignmentSerializer(
                    assignment, data=assignment_data, partial=True
                )
                if not serializer.is_valid() and not upload:
                    # What the AI returned cannot be saved: for typed text that
                    # is a failed extraction (owner 2026-12-03). The field
                    # errors are AI output and stay in the log only as names.
                    logger.warning(
                        "Typed extraction refused by the save: fields=%s",
                        sorted(serializer.errors),
                    )
                    raise AssignmentExtractionFailedError()
                serializer.is_valid(raise_exception=True)
                serializer.save()
                apply_requested_status(assignment)
                if is_new:
                    pending.finish(assignment, user, processing_task_id)
                if on_saved is not None:
                    on_saved()

        if assignment.submissions.exists():
            from students.services import notify_students_of_assignment_edit

            notify_students_of_assignment_edit(assignment)

        return assignment

    @classmethod
    def extract_assignment(cls, user, assignment, content):
        from .serializers import AssignmentListSerializer

        updated_assignment = cls.update_assignment_from_extraction(
            user, assignment, content, keep_existing_title=True
        )
        return AssignmentListSerializer(updated_assignment)
