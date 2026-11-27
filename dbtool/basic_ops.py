"""Basic database manipulation operations (list, inspect, create, drop, query)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .config import ServerProfile
from .connection import connect

# Names that must never be dropped by this tool.
SYSTEM_DATABASES = {"mysql", "information_schema", "performance_schema", "sys"}


def _quote_ident(name: str) -> str:
    """Safely quote a MySQL identifier (backticks, escape embedded backticks)."""
    return "`" + name.replace("`", "``") + "`"


def list_databases(profile: ServerProfile, include_system: bool = False) -> List[str]:
    with connect(profile) as conn:
        cur = conn.cursor()
        cur.execute("SHOW DATABASES")
        names = [row[0] for row in cur.fetchall()]
        cur.close()
    if not include_system:
        names = [n for n in names if n not in SYSTEM_DATABASES]
    return names


def database_exists(profile: ServerProfile, database: str) -> bool:
    with connect(profile) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA "
            "WHERE SCHEMA_NAME = %s",
            (database,),
        )
        found = cur.fetchone() is not None
        cur.close()
    return found


def list_tables(profile: ServerProfile, database: str) -> List[Dict[str, Any]]:
    """Return tables in a database with row-count estimates and sizes."""
    query = """
        SELECT
            TABLE_NAME,
            ENGINE,
            TABLE_ROWS,
            DATA_LENGTH + INDEX_LENGTH AS SIZE_BYTES
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s
        ORDER BY TABLE_NAME
    """
    with connect(profile) as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(query, (database,))
        rows = cur.fetchall()
        cur.close()
    return rows


def database_size(profile: ServerProfile, database: str) -> Tuple[int, int]:
    """Return (approx_row_count, size_bytes) for a database."""
    query = """
        SELECT
            COALESCE(SUM(TABLE_ROWS), 0)                        AS total_rows,
            COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0)        AS total_bytes
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s
    """
    with connect(profile) as conn:
        cur = conn.cursor()
        cur.execute(query, (database,))
        rows, size = cur.fetchone()
        cur.close()
    return int(rows or 0), int(size or 0)


def database_info(profile: ServerProfile, database: str) -> Dict[str, Any]:
    """Return a detailed, on-demand summary of a single database.

    Aggregates information_schema so it is only run when explicitly requested,
    not for every database in a listing.
    """
    if not database_exists(profile, database):
        raise ValueError(f"Database '{database}' does not exist.")

    schema_q = """
        SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME
        FROM information_schema.SCHEMATA
        WHERE SCHEMA_NAME = %s
    """
    agg_q = """
        SELECT
            COALESCE(SUM(TABLE_TYPE = 'BASE TABLE'), 0)   AS table_count,
            COALESCE(SUM(TABLE_TYPE = 'VIEW'), 0)         AS view_count,
            COALESCE(SUM(TABLE_ROWS), 0)                  AS total_rows,
            COALESCE(SUM(DATA_LENGTH), 0)                 AS data_bytes,
            COALESCE(SUM(INDEX_LENGTH), 0)                AS index_bytes,
            COUNT(DISTINCT ENGINE)                        AS engine_count
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s
    """
    engines_q = """
        SELECT ENGINE, COUNT(*)
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s AND ENGINE IS NOT NULL
        GROUP BY ENGINE
        ORDER BY COUNT(*) DESC
    """
    with connect(profile) as conn:
        cur = conn.cursor()
        cur.execute(schema_q, (database,))
        row = cur.fetchone()
        charset, collation = (row[0], row[1]) if row else (None, None)

        cur.execute(agg_q, (database,))
        table_count, view_count, total_rows, data_bytes, index_bytes, _ = cur.fetchone()

        cur.execute(engines_q, (database,))
        engines = {eng: int(cnt) for eng, cnt in cur.fetchall()}
        cur.close()

    data_bytes = int(data_bytes or 0)
    index_bytes = int(index_bytes or 0)
    return {
        "name": database,
        "charset": charset,
        "collation": collation,
        "table_count": int(table_count or 0),
        "view_count": int(view_count or 0),
        "total_rows": int(total_rows or 0),
        "data_bytes": data_bytes,
        "index_bytes": index_bytes,
        "total_bytes": data_bytes + index_bytes,
        "engines": engines,
    }


def create_database(
    profile: ServerProfile,
    database: str,
    charset: str = "utf8mb4",
    collation: str = "utf8mb4_unicode_ci",
    if_not_exists: bool = True,
) -> None:
    clause = "IF NOT EXISTS " if if_not_exists else ""
    sql = (
        f"CREATE DATABASE {clause}{_quote_ident(database)} "
        f"CHARACTER SET {charset} COLLATE {collation}"
    )
    with connect(profile) as conn:
        cur = conn.cursor()
        cur.execute(sql)
        cur.close()


def drop_database(profile: ServerProfile, database: str) -> None:
    if database in SYSTEM_DATABASES:
        raise ValueError(f"Refusing to drop protected system database '{database}'.")
    with connect(profile) as conn:
        cur = conn.cursor()
        cur.execute(f"DROP DATABASE IF EXISTS {_quote_ident(database)}")
        cur.close()


def run_query(
    profile: ServerProfile,
    sql: str,
    database: Optional[str] = None,
) -> Tuple[List[str], List[Tuple[Any, ...]], int]:
    """
    Execute an arbitrary SQL statement.

    Returns (columns, rows, rowcount). For non-SELECT statements columns/rows
    are empty and rowcount reflects affected rows.
    """
    with connect(profile, database=database, autocommit=True) as conn:
        cur = conn.cursor()
        cur.execute(sql)
        if cur.description:
            columns = [c[0] for c in cur.description]
            rows = cur.fetchall()
            rowcount = len(rows)
        else:
            columns = []
            rows = []
            rowcount = cur.rowcount
        cur.close()
    return columns, rows, rowcount


def server_version(profile: ServerProfile) -> str:
    with connect(profile) as conn:
        cur = conn.cursor()
        cur.execute("SELECT VERSION()")
        version = cur.fetchone()[0]
        cur.close()
    return version
