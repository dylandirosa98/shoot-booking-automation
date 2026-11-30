"""gunicorn settings for the Cloudflare container (used by serve.sh).

Django is started once, in the gunicorn master: migrations run there (on_starting), the app is loaded
(preload_app) and the workers are forked from it. On Cloudflare's small instances every extra Python
start of Django costs seconds of cold start.
"""
import os

bind = f"0.0.0.0:{os.getenv('PORT', '8080')}"
wsgi_app = "config.wsgi:application"
workers = int(os.getenv("WEB_CONCURRENCY", "2"))
threads = int(os.getenv("WEB_THREADS", "4"))
timeout = 300          # a timed-job tick may take a while (one Google Calendar call per open invite)
graceful_timeout = 30  # on SIGTERM, finish requests in flight, then Litestream makes its final copy
preload_app = True
accesslog = "-"
errorlog = "-"


def on_starting(server):
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django
    django.setup()
    from django.core.management import call_command
    call_command("migrate", interactive=False, verbosity=1)
    from django.db import connections
    connections.close_all()


def pre_fork(server, worker):
    # Never hand an open SQLite connection from the master to a forked worker.
    from django.db import connections
    connections.close_all()
