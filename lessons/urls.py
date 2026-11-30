from django.urls import path
from rest_framework.routers import SimpleRouter

from . import export_views, upload_views, views

router = SimpleRouter(trailing_slash=False)
router.register(r"lessons", views.LessonViewSet, basename="lesson")

urlpatterns = [
    # Before router.urls: its lessons/{pk} would otherwise match "upload".
    path(
        "lessons/upload",
        upload_views.LessonUploadView.as_view(),
        name="lesson-upload",
    ),
    *router.urls,
    path(
        "lessons/<str:pk>/download-pdf",
        export_views.LessonPdfView.as_view(),
        name="lesson-download-pdf",
    ),
    path(
        "lessons/<str:pk>/download-docx",
        export_views.LessonDocxView.as_view(),
        name="lesson-download-docx",
    ),
]
