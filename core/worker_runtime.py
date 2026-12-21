"""Shared runtime helpers for the long-running background workers."""
from __future__ import annotations

from django.db import connections


def refresh_database_connections() -> None:
    """Drop broken or expired database connections before a unit of work.

    Django only does this around HTTP requests. A management command that loops
    forever never gets it, so once PostgreSQL drops the connection every later
    query fails until the container is restarted. Call this at the start of each
    cycle. With ``CONN_HEALTH_CHECKS`` on, it also re-arms the check that lets
    the very next query reconnect instead of failing once first.

    Connections inside a transaction are left alone: closing one there would
    break the caller's atomic block (a ``TestCase``, for example).
    """
    for connection in connections.all(initialized_only=True):
        if not connection.in_atomic_block:
            connection.close_if_unusable_or_obsolete()
