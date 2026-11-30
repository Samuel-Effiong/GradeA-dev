from rest_framework.routers import SimpleRouter

from . import views

router = SimpleRouter(trailing_slash=False)
router.register(r"lessons", views.LessonViewSet, basename="lesson")

urlpatterns = router.urls
