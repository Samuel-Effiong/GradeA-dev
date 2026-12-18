"""
WSGI config for AutoGrader project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

from AutoGrader.process_hardening import make_non_dumpable

# Word uploads (PLAN §4.1 layer 4): each gunicorn worker, whatever the
# start command (the master is covered by gunicorn.conf.py).
make_non_dumpable()

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "AutoGrader.settings")

application = get_wsgi_application()
