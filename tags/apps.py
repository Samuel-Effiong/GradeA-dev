from django.apps import AppConfig


class TagsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "tags"

    def ready(self):
        # D/F2 C2: a department's tags follow its content when the department
        # is deleted (moved on "reassign", removed otherwise), and are never
        # counted as content themselves (tags.services).
        from departments import registry

        from . import signals  # noqa: F401  (registers the receiver)
        from . import services

        registry.register(
            registry.ContentKind(
                "tags",
                services._never_counted,
                services.move_department_tags,
                services.delete_department_tags,
            )
        )
