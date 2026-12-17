"""Retry SQL Server deadlock victims around safe reads or complete atomic writes."""
import re
import secrets
import time
from functools import wraps

from django.db import Error, connection


def is_deadlock(exc):
    if not isinstance(exc, Error):
        return False
    args = exc.args
    if len(args) == 1 and str(args[0]).strip() == "1205":
        return True
    if len(args) == 1 and re.fullmatch(r"""\(\s*['"]40001['"]\s*,\s*.*\(1205\).*\)""",
                                       str(args[0]).strip(), re.DOTALL):
        return True
    return bool(args and str(args[0]).strip() == "40001"
                and any(re.search(r"\(1205\)", str(arg)) for arg in args[1:])) or any(
                    re.search(r"\[40001\].*\(1205\)", str(arg)) for arg in args)


def retry_deadlock(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        for attempt in range(3):
            try:
                return fn(*args, **kwargs)
            except Error as exc:
                if attempt == 2 or connection.needs_rollback or not is_deadlock(exc):
                    raise
                time.sleep(0.04 * (2 ** attempt) + secrets.randbelow(40) / 1000)
    return wrapped
