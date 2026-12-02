from django.urls import path
from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register(r"tags", views.TagViewSet, basename="tag")

# D/F2 C2: department tags under F1's two prefixes (members, school admin).
MEMBER = "departments/<str:department_id>/tags"
ADMIN = "school-admin/departments/<str:department_id>/tags"
TAG = "<str:tag_id>"

urlpatterns = router.urls + [
    path(
        "assignments/<uuid:pk>/tags",
        views.AssignmentTagsView.as_view(),
        name="assignment-tags",
    ),
    path(MEMBER, views.DepartmentTagListView.as_view(), name="department-tag-list"),
    path(
        f"{MEMBER}/{TAG}",
        views.DepartmentTagDetailView.as_view(),
        name="department-tag-detail",
    ),
    path(
        f"{MEMBER}/{TAG}/impact",
        views.DepartmentTagImpactView.as_view(),
        name="department-tag-impact",
    ),
    path(
        f"{MEMBER}/{TAG}/merge",
        views.DepartmentTagMergeView.as_view(),
        name="department-tag-merge",
    ),
    path(
        ADMIN,
        views.AdminDepartmentTagListView.as_view(),
        name="admin-department-tag-list",
    ),
    path(
        f"{ADMIN}/{TAG}",
        views.AdminDepartmentTagDetailView.as_view(),
        name="admin-department-tag-detail",
    ),
    path(
        f"{ADMIN}/{TAG}/impact",
        views.AdminDepartmentTagImpactView.as_view(),
        name="admin-department-tag-impact",
    ),
    path(
        f"{ADMIN}/{TAG}/merge",
        views.AdminDepartmentTagMergeView.as_view(),
        name="admin-department-tag-merge",
    ),
]
