"""
DRF exception handler that softens database schema errors on white-label DBs.

Missing tables/columns must not cascade into opaque 500s for CRM list screens.
"""
import logging

from django.db import connection
from django.db.utils import OperationalError, ProgrammingError
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

logger = logging.getLogger(__name__)


def _rollback():
    try:
        connection.rollback()
    except Exception:
        pass


def _path(context) -> str:
    request = context.get('request')
    if not request:
        return ''
    return (getattr(request, 'path', '') or '').rstrip('/')


def soft_db_exception_handler(exc, context):
    response = drf_exception_handler(exc, context)
    if response is not None:
        return response

    if not isinstance(exc, (ProgrammingError, OperationalError)):
        return None

    logger.exception("Unhandled DB error in view %s", context.get('view'))
    _rollback()

    path = _path(context)

    if path.endswith('/api/stats'):
        return Response({
            'totalRevenue': 0.0,
            'pendingRevenue': 0.0,
            'totalClients': 0,
            'recentTransactions': [],
            'recentMessages': [],
        })

    if path.endswith('/api/news/all') or path.endswith('/api/news'):
        return Response({'news': []})

    if path.endswith('/api/notifications/unread-messages-count'):
        return Response({'unreadCount': 0})

    if '/api/notifications' in path:
        return Response({
            'notifications': [],
            'unreadCount': 0,
            'pagination': {'page': 1, 'limit': 20, 'total': 0, 'totalPages': 1},
        })

    if path.endswith('/api/transactions'):
        return Response({'transactions': []})

    if path.endswith('/api/positions'):
        return Response({
            'positions': [],
            'products': [],
            'clients': [],
            'counts': {'pending': 0, 'open': 0, 'closed': 0},
            'pagination': {'page': 1, 'limit': 50, 'total': 0, 'total_pages': 1},
        })

    if path.endswith('/api/users'):
        return Response({'users': []})

    if '/api/messaging/inbox' in path:
        return Response({
            'requests': [],
            'pagination': {'page': 1, 'limit': 10, 'total': 0, 'totalPages': 1, 'hasMore': False},
        })

    if path.endswith('/api/wallets'):
        return Response({'wallets': []})

    if path.endswith('/api/ribs'):
        return Response({'ribs': []})

    if path.endswith('/api/useful-links'):
        return Response({'usefulLinks': []})

    if path.endswith('/api/assets'):
        return Response({'assets': []})

    if path.endswith('/api/products'):
        return Response({'products': []})

    if path.endswith('/api/token/refresh'):
        return Response({'detail': 'Token is invalid or expired.'}, status=401)

    return Response(
        {'detail': 'Erreur de schéma base de données', 'error': str(exc)[:300]},
        status=503,
    )
