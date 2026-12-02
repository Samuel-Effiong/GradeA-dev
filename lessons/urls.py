from django.urls import path
from rest_framework.routers import SimpleRouter

from . import department_views, export_views, generation_views, upload_views, views

router = SimpleRouter(trailing_slash=False)
router.register(r"lessons", views.LessonViewSet, basename="lesson")

urlpatterns = [
    # Before router.urls: its lessons/{pk} would otherwise match "upload".
    path(
        "lessons/upload",
        upload_views.LessonUploadView.as_view(),
        name="lesson-upload",
    ),
    path("lessons/search", views.LessonSearchView.as_view(), name="lesson-search"),
    # S9: version history.
    path(
        "lessons/<str:pk>/versions",
        views.LessonVersionListView.as_view(),
        name="lesson-version-list",
    ),
    path(
        "lessons/<str:pk>/versions/<str:number>",
        views.LessonVersionDetailView.as_view(),
        name="lesson-version-detail",
    ),
    path(
        "lessons/<str:pk>/versions/<str:number>/restore",
        views.LessonVersionRestoreView.as_view(),
        name="lesson-version-restore",
    ),
    # S4: create with AI.
    path(
        "lessons/generate/estimate",
        generation_views.LessonGenerateEstimateView.as_view(),
        name="lesson-generate-estimate",
    ),
    path(
        "lessons/generate",
        generation_views.LessonGenerateView.as_view(),
        name="lesson-generate",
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
    # S6: department lessons on F1's two prefixes.
    path(
        "departments/<str:department_id>/lessons",
        department_views.DepartmentLessonListView.as_view(),
        name="department-lesson-list",
    ),
    path(
        "departments/<str:department_id>/lessons/upload",
        department_views.DepartmentLessonUploadView.as_view(),
        name="department-lesson-upload",
    ),
    path(
        "school-admin/departments/<str:department_id>/lessons",
        department_views.AdminDepartmentLessonListView.as_view(),
        name="admin-department-lesson-list",
    ),
    path(
        "school-admin/departments/<str:department_id>/lessons/upload",
        department_views.AdminDepartmentLessonUploadView.as_view(),
        name="admin-department-lesson-upload",
    ),
    # S4: before the detail route, whose <pk> would otherwise match "generate".
    path(
        "school-admin/departments/<str:department_id>/lessons/generate",
        generation_views.AdminDepartmentLessonGenerateView.as_view(),
        name="admin-department-lesson-generate",
    ),
    path(
        "school-admin/departments/<str:department_id>/lessons/<str:pk>",
        department_views.AdminDepartmentLessonDetailView.as_view(),
        name="admin-department-lesson-detail",
    ),
    path(
        "school-admin/departments/<str:department_id>/lessons/<str:pk>/versions",
        department_views.AdminDepartmentLessonVersionListView.as_view(),
        name="admin-department-lesson-version-list",
    ),
    path(
        "school-admin/departments/<str:department_id>/lessons/<str:pk>/versions/"
        "<str:number>",
        department_views.AdminDepartmentLessonVersionDetailView.as_view(),
        name="admin-department-lesson-version-detail",
    ),
    path(
        "school-admin/departments/<str:department_id>/lessons/<str:pk>/versions/"
        "<str:number>/restore",
        department_views.AdminDepartmentLessonVersionRestoreView.as_view(),
        name="admin-department-lesson-version-restore",
    ),
]
