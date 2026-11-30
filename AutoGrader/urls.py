"""
URL configuration for AutoGrader project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView

from users.views import TokenObtainPairView, TokenRefreshView  # , task_status

from .handlers import json_400, json_403, json_404, json_500
from .health import beat_health_check, client_identity, health

handler400 = json_400
handler403 = json_403
handler404 = json_404
handler500 = json_500

schema_urlpatterns = [
    path("", SpectacularAPIView.as_view(), name="schema"),
    path(
        "swagger-ui",
        SpectacularSwaggerView.as_view(url_name="schema"),
        name="swagger-ui",
    ),
]

core_urlpatterns = [
    path("", include("audit.urls")),
    path("", include("assignments.urls")),
    path("", include("classrooms.urls")),
    path("", include("users.urls")),
    path("", include("students.urls")),
    path("", include("billing.urls")),
    path("", include("dashboard.urls")),
    # Epic C1: dark until TAGS_ENABLED (tags/views.py).
    path("", include("tags.urls")),
    # Epic F1: dark until DEPARTMENTS_ENABLED (departments/views.py).
    path("", include("departments.urls")),
    # D/F2: lessons, dark until LESSONS_ENABLED (lessons/views.py).
    path("", include("lessons.urls")),
    # D/F2 S7: the shared library, dark until DEPARTMENTS_ENABLED.
    path("", include("library.urls")),
    path("auth/login", TokenObtainPairView.as_view(), name="login"),
    path("auth/refresh", TokenRefreshView.as_view(), name="refresh"),
    path("health", health, name="health"),
    # Separate from "health" on purpose - see AutoGrader/health.py's module
    # docstring for why Beat's liveness must not gate web deploys.
    path("health/beat", beat_health_check, name="beat-health"),
    # 404s unless EXPOSE_CLIENT_DIAGNOSTICS is set - see AutoGrader/health.py.
    path("health/client", client_identity, name="client-identity"),
]

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", include(schema_urlpatterns)),
    path("api/v1/", include(core_urlpatterns)),
]
