"""D/F2 S5: download a lesson as PDF or Word (BE-D-09, owner Q3 B, Q17 A).

GET /lessons/{pk}/download?file_type=pdf|docx (one endpoint, owner 2 Dec
2026); the PDF when file_type is missing, 400 for any other value. Who may
export is who may read (`lessons.access.readable_lesson`); any other id is
the house 404, decided before file_type is read and before anything renders
(P0 row 17). The name is file_type because DRF reserves ?format=.

The PDF renders in the web process through the shared Chromium renderer
(it cannot start on the gevent worker, plan finding 11). It is cache-first,
keyed on the lesson's id and version: a save bumps the version, so an old
render is never served and nothing needs invalidating by hand. When the
shared renderer is full the answer is 503 with Retry-After and W19, the
text assignment downloads already show. Word is built on each request
(python-docx, no fetching, milliseconds).

Both run inside the zero-credit scope `lesson.export`, and each download
records DATA_EXPORT (FR-A-01) with counts only, never the title or text.
"""

import logging
import re
from io import BytesIO
from urllib.parse import quote

from django.conf import settings
from django.core.cache import cache
from django.http import FileResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from assignments.pdf_renderer import PDFRendererBusy
from audit.emitter import emit
from audit.enums import AuditAction
from billing.zero_credit import register_zero_credit_operations, zero_credit_scope
from classrooms.permissions import IsTeacher

from . import access, docs, wording
from .export import render_lesson_docx, render_lesson_pdf
from .serializers import LessonDownloadQuerySerializer
from .views import DarkUntilEnabled

logger = logging.getLogger(__name__)

register_zero_credit_operations("lesson.export")

PDF_TYPE = "application/pdf"
DOCX_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
#: Outside the "lessons:" namespace, like assignments.pdf_cache. Bump the
#: version after a change to the export layout.
CACHE_KEY_PREFIX = "lessonpdf:v1"
RETRY_AFTER_SECONDS = "5"


def _cache_key(lesson):
    return f"{CACHE_KEY_PREFIX}:{lesson.pk}:{lesson.version}"


def _cached_pdf(lesson):
    if not getattr(settings, "ASSIGNMENT_PDF_CACHE_ENABLED", True):
        return None
    try:
        return cache.get(_cache_key(lesson))
    except Exception:
        logger.exception("[PDF] lesson cache read failed - rendering fresh.")
        return None


def _store_pdf(lesson, pdf_bytes):
    if not getattr(settings, "ASSIGNMENT_PDF_CACHE_ENABLED", True):
        return
    cap = getattr(settings, "ASSIGNMENT_PDF_CACHE_MAX_BYTES", 5 * 1024 * 1024)
    if cap and len(pdf_bytes) > cap:
        return
    ttl = getattr(settings, "ASSIGNMENT_PDF_CACHE_TTL_SECONDS", 60 * 60 * 24)
    try:
        cache.set(_cache_key(lesson), pdf_bytes, timeout=ttl)
    except Exception:
        logger.exception("[PDF] lesson cache write failed - not cached.")


def _file_response(lesson, payload, content_type, extension):
    """The same naming rules as assignment downloads: word characters,
    spaces and hyphens only, an ASCII fallback, and RFC 5987 filename*."""
    safe_title = re.sub(r"[^\w\s-]", "", lesson.title or "").strip() or "lesson"
    ascii_fallback = (
        safe_title.encode("ascii", "ignore").decode("ascii").strip() or "lesson"
    )
    response = FileResponse(BytesIO(payload), content_type=content_type)
    response["Content-Disposition"] = (
        f'attachment; filename="{ascii_fallback}.{extension}"; '
        f"filename*=UTF-8''{quote(f'{safe_title}.{extension}')}"
    )
    return response


def _record(request, lesson, payload):
    emit(
        AuditAction.DATA_EXPORT,
        actor=request.user,
        request=request,
        target_type="Lesson",
        target_id=lesson.pk,
        metadata={"file_count": 1, "file_size_bytes": len(payload)},
    )


FILE_REPLY = OpenApiResponse(OpenApiTypes.BINARY, description="The file.")


def _busy(exc):
    logger.warning("Lesson PDF shed under load: %s", exc)
    response = Response(
        {"error": wording.PDF_BUSY}, status=status.HTTP_503_SERVICE_UNAVAILABLE
    )
    response["Retry-After"] = RETRY_AFTER_SECONDS
    return response


def _pdf(lesson):
    """The cached render, or a fresh one (PDFRendererBusy when full)."""
    payload = _cached_pdf(lesson)
    if payload is None:
        payload = render_lesson_pdf(lesson.title, lesson.content)
        _store_pdf(lesson, payload)
    return payload


_DOWNLOAD_DESCRIPTION = (
    "The lesson as a PDF or Word (.docx) file, made from its saved content. "
    "No credits. Pictures are not included in the Word file. 503 with a "
    "Retry-After header when the PDF service is busy: try again then."
)


def download_doc(tag, summary, not_found=""):
    """The download's schema; `not_found` adds who gets the 404."""
    return extend_schema(
        tags=[tag],
        summary=summary,
        description=_DOWNLOAD_DESCRIPTION + not_found,
        parameters=[LessonDownloadQuerySerializer],
        responses={
            (200, PDF_TYPE): FILE_REPLY,
            (200, DOCX_TYPE): FILE_REPLY,
            400: OpenApiResponse(docs.ERROR_BODY, description="A field is not valid."),
            403: docs.FORBIDDEN,
            404: docs.NOT_FOUND,
            503: OpenApiResponse(
                description='Busy; body {"error": <sentence>}, Retry-After set.'
            ),
        },
    )


class LessonDownloadView(DarkUntilEnabled, APIView):
    permission_classes = (IsTeacher,)

    def lesson(self, request, **kwargs):
        """The lesson the caller may download, else the house 404 (the
        admin's route finds it as its read route does)."""
        return access.readable_lesson(request.user, kwargs["pk"])

    @download_doc(docs.TEACHER_TAG, "Download a lesson as PDF or Word (teacher)")
    def get(self, request, **kwargs):
        # The lesson first: a bad file_type never says whether one exists.
        lesson = self.lesson(request, **kwargs)
        # A plain dict: from a QueryDict, DRF reads "" as "not sent" (the PDF).
        query = LessonDownloadQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        file_type = query.validated_data["file_type"]
        with zero_credit_scope("lesson.export"):
            if file_type == "docx":
                payload = render_lesson_docx(lesson.title, lesson.content)
            else:
                try:
                    payload = _pdf(lesson)
                except PDFRendererBusy as exc:
                    return _busy(exc)
        _record(request, lesson, payload)
        content_type = DOCX_TYPE if file_type == "docx" else PDF_TYPE
        return _file_response(lesson, payload, content_type, file_type)
