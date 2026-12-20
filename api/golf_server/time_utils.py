"""Naive UTC helpers matching existing SQLite/PostgreSQL DateTime columns."""
from datetime import datetime, timezone


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utcfromtimestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).replace(tzinfo=None)
