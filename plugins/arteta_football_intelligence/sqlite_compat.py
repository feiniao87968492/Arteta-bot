import sys


def ensure_sqlite_compat():
    try:
        import pysqlite3
    except ImportError:
        return
    required = (
        "DatabaseError", "Error", "IntegrityError", "NotSupportedError",
        "OperationalError", "ProgrammingError", "Row", "Warning", "sqlite_version_info",
    )
    if callable(getattr(pysqlite3, "connect", None)) and all(
        hasattr(pysqlite3, name) for name in required
    ):
        sys.modules["sqlite3"] = pysqlite3
