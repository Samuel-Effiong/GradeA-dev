from django.apps import AppConfig


class LibraryConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "library"

    def ready(self):
        # A tag's impact, merge, delete and the department move cover
        # library entry links (C2's mapping).
        from departments import registry
        from tags import services as tag_services

        from . import service
        from .models import LibraryEntryTag

        tag_services.register_link("library_entry", LibraryEntryTag, "entry_id")
        # BE-F-12: a department delete moves or removes its entries (W17).
        registry.register(
            registry.ContentKind(
                "library_entries",
                service.count_department_entries,
                service.move_department_entries,
                service.delete_department_entries,
            )
        )
