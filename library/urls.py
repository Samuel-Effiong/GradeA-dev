from django.urls import path

from . import views

MEMBER = "departments/<str:department_id>/library"
ADMIN = "school-admin/departments/<str:department_id>/library"

urlpatterns = [
    path(MEMBER, views.MemberLibraryView.as_view(), name="department-library-list"),
    # Before the entry route, so "copy-in" is never read as an entry id.
    path(
        f"{MEMBER}/copy-in",
        views.CopyInView.as_view(),
        name="department-library-copy-in",
    ),
    path(
        f"{MEMBER}/<str:entry_id>",
        views.MemberEntryView.as_view(),
        name="department-library-detail",
    ),
    path("library/copy-out", views.CopyOutView.as_view(), name="library-copy-out"),
    path(ADMIN, views.AdminLibraryView.as_view(), name="admin-department-library-list"),
    path(
        f"{ADMIN}/<str:entry_id>",
        views.AdminEntryView.as_view(),
        name="admin-department-library-detail",
    ),
]
