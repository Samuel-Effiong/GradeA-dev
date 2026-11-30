"""D/F2 S4: the create-with-AI task (lessons.generation.run)."""

from celery import shared_task


@shared_task(bind=True)
def generate_lesson_async(self, processing_task_id=None):
    """One lesson from the form in the row's meta; the row says what
    happened (polled on GET tasks/status/{celery id})."""
    from . import generation

    generation.run(processing_task_id)
