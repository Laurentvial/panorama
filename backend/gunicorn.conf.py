"""
Gunicorn config for Render/Scalingo.

Avoid --preload: forked workers inherit closed DB sockets and then raise
InterfaceError('connection already closed') on the first request (e.g. /api/token/).
"""

import os


bind = f"0.0.0.0:{os.getenv('PORT', '8000')}"
workers = int(os.getenv("WEB_CONCURRENCY", "2"))
threads = int(os.getenv("GUNICORN_THREADS", "2"))
timeout = int(os.getenv("GUNICORN_TIMEOUT", "300"))
keepalive = 5
accesslog = "-"
errorlog = "-"
loglevel = os.getenv("GUNICORN_LOG_LEVEL", "info")
# Explicitly disable preload even if a start command passes --preload.
preload_app = False


def post_fork(server, worker):
    """Drop any inherited DB wrappers after worker fork."""
    try:
        import django

        if not django.apps.apps.ready:
            return
        from django.db import connections

        for conn in connections.all():
            try:
                conn.close()
            except Exception:
                try:
                    conn.connection = None
                except Exception:
                    pass
    except Exception as exc:
        server.log.warning("post_fork DB reset failed: %s", exc)
