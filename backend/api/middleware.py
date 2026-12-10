"""
Database connection management middleware.

This middleware ensures database connections are closed after each request
to prevent connection pool exhaustion, especially important for databases
with limited connection slots (e.g., Scalingo PostgreSQL).
"""
import os
import time
from django.conf import settings
from django.db import connections, close_old_connections
from django.db import connection as default_connection, reset_queries
import logging

logger = logging.getLogger(__name__)


class PositionAuditMiddleware:
    """
    Expose the authenticated Django user on thread-local for Position deletion audit
    (pre_delete) during the same HTTP request.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from api.position_audit import clear_request_user_for_audit, set_request_user_for_audit

        user = getattr(request, 'user', None)
        uid = user.pk if user is not None and getattr(user, 'is_authenticated', False) else None
        set_request_user_for_audit(uid)
        try:
            return self.get_response(request)
        finally:
            clear_request_user_for_audit()


class CloseDBConnectionsMiddleware:
    """
    Middleware to aggressively close all database connections after each request.
    
    This prevents connection pool exhaustion by ensuring connections
    are immediately released back to the pool after request processing.
    """
    
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Always drop stale/closed connections before handling the request.
        # When CONN_MAX_AGE > 0 we keep healthy connections; when it is 0 we
        # close everything after the response so Scalingo/Render pool slots free up.
        conn_max_age = (
            getattr(settings, "CONN_MAX_AGE", None)
            if getattr(settings, "CONN_MAX_AGE", None) is not None
            else settings.DATABASES.get("default", {}).get("CONN_MAX_AGE", 0)
        )
        persist = conn_max_age not in (0, "0", None)

        self._prepare_connections(close_all=not persist)
        try:
            return self.get_response(request)
        finally:
            if not persist:
                self._prepare_connections(close_all=True)

    def _prepare_connections(self, close_all=False):
        """
        Reset DB wrappers safely via Django's public API only.

        Never call DatabaseWrapper._close() directly and never leave a closed
        psycopg connection object attached — that causes:
        InterfaceError('connection already closed') on the next request.
        """
        try:
            close_old_connections()
        except Exception as e:
            logger.warning(f"Error closing old connections: {e}")

        for conn in connections.all():
            try:
                if close_all:
                    conn.close()
                else:
                    # Persist mode: still discard unusable / server-closed connections.
                    close_if_unusable = getattr(conn, "close_if_unusable_or_obsolete", None)
                    if callable(close_if_unusable):
                        close_if_unusable()
                    else:
                        underlying = getattr(conn, "connection", None)
                        if underlying is not None and getattr(underlying, "closed", False):
                            conn.close()
            except Exception as e:
                logger.debug(f"Error preparing connection {conn}: {e}")
                try:
                    conn.connection = None
                except Exception:
                    pass


class SQLProfileMiddleware:
    """
    Optional request-level SQL profiling for development.

    Enabled when SQL_PROFILE=true and DEBUG=true.
    Adds response headers and logs query count and timing.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        enabled = (
            getattr(settings, "DEBUG", False)
            and os.getenv("SQL_PROFILE", "").lower() in ("1", "true", "yes", "on")
        )

        if not enabled:
            return self.get_response(request)

        # connection.queries is only populated when DEBUG=True.
        reset_queries()
        start = time.perf_counter()
        response = self.get_response(request)
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        queries = list(getattr(default_connection, "queries", []) or [])
        query_count = len(queries)
        sql_time_ms = 0.0
        for q in queries:
            try:
                sql_time_ms += float(q.get("time", 0) or 0) * 1000.0
            except Exception:
                continue

        # Keep headers short and numeric for easy parsing.
        response["X-Profile-Queries"] = str(query_count)
        response["X-Profile-SQL-Ms"] = f"{sql_time_ms:.2f}"
        response["X-Profile-Resp-Ms"] = f"{elapsed_ms:.2f}"

        try:
            path = getattr(request, "path", "")
            method = getattr(request, "method", "")
            logger.info(
                "SQL profile %s %s: %s queries, sql=%.2fms, resp=%.2fms",
                method,
                path,
                query_count,
                sql_time_ms,
                elapsed_ms,
            )
        except Exception:
            pass

        return response
