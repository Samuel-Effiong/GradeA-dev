from django.apps import AppConfig


class LessonsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "lessons"

    def ready(self):
        # A tag's impact, merge and delete cover lesson links (C2's mapping).
        from tags import services as tag_services

        from .models import LessonTag

        tag_services.register_link("lesson", LessonTag, "lesson_id")

        # S6, BE-F-12: a department's lessons are content the department
        # delete counts, and moves or deletes on the admin's choice. "lessons"
        # sorts before "tags", so the lessons move before their tags do.
        from departments import registry

        from . import service

        registry.register(
            registry.ContentKind(
                "lessons",
                service.count_department_lessons,
                service.move_department_lessons,
                service.delete_department_lessons,
                delete_metadata=lambda department: {
                    "tag_links_removed": service.count_department_lesson_tag_links(
                        department
                    )
                },
            )
        )
