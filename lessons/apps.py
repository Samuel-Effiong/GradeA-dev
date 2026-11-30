from django.apps import AppConfig


class LessonsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "lessons"

    def ready(self):
        # A tag's impact, merge and delete cover lesson links (C2's mapping).
        from tags import services as tag_services

        from .models import LessonTag

        tag_services.register_link("lesson", LessonTag, "lesson_id")
