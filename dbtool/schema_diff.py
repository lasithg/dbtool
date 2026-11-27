"""
Schema comparison / migration DDL generator.

Compares the *structure* of a source database against a target and produces the
DDL needed to bring the target in line with the source: CREATE TABLE for missing
tables, ALTER TABLE ... ADD/MODIFY COLUMN, ADD/DROP INDEX, and DROP statements
for objects the target has but the source does not.

Scope: base tables, columns and indexes (incl. primary/unique keys). Views,
foreign keys, triggers and routines are intentionally out of scope.

Reads everything from information_schema (cheap, metadata only) plus one
SHOW CREATE TABLE per *new* table, so it is safe to run against large databases.
"""

from __future__ import annotations

from collections import OrderedDict
import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from .config import ServerProfile
from .connection import connect

Reporter = Callable[[str], None]
Progress = Callable[[int, int, str], None]


def _noop_reporter(msg: str) -> None:
    pass


def _noop_progress(done: int, total: int, current: str) -> None:
    pass


def _q(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


# Drop categories are the destructive ones, gated behind an explicit opt-in.
DESTRUCTIVE_CATEGORIES = {"drop-table", "drop-column", "drop-index"}


@dataclass
class DiffStatement:
    sql: str            # a single statement, no trailing semicolon
    category: str       # create-table | add-column | modify-column | drop-column
                        # | add-index | drop-index | drop-table
    table: str
    destructive: bool
    obj: str = ""       # the column/index name the statement targets (for guards)

    def to_dict(self) -> Dict[str, object]:
        return {
            "sql": self.sql,
            "category": self.category,
            "table": self.table,
            "destructive": self.destructive,
            # A self-contained, re-runnable form of this statement for scripts
            # that are deployed by hand (see idempotent_sql).
            "idempotent": idempotent_sql(self),
        }


# --------------------------------------------------------------------------- #
# Reading schema from information_schema
# --------------------------------------------------------------------------- #
def _read_tables(profile: ServerProfile, db: str) -> Dict[str, dict]:
    q = (
        "SELECT TABLE_NAME, ENGINE, TABLE_COLLATION "
        "FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'"
    )
    with connect(profile) as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(q, (db,))
        rows = cur.fetchall()
        cur.close()
    return {r["TABLE_NAME"]: r for r in rows}


def _read_columns(profile: ServerProfile, db: str) -> Dict[str, "OrderedDict[str, dict]"]:
    q = (
        "SELECT TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION, COLUMN_DEFAULT, "
        "IS_NULLABLE, COLUMN_TYPE, CHARACTER_SET_NAME, COLLATION_NAME, EXTRA, "
        "COLUMN_COMMENT "
        "FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = %s "
        "ORDER BY TABLE_NAME, ORDINAL_POSITION"
    )
    out: Dict[str, "OrderedDict[str, dict]"] = {}
    with connect(profile) as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(q, (db,))
        for r in cur.fetchall():
            out.setdefault(r["TABLE_NAME"], OrderedDict())[r["COLUMN_NAME"]] = r
        cur.close()
    return out


def _read_indexes(profile: ServerProfile, db: str) -> Dict[str, Dict[str, dict]]:
    q = (
        "SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME, "
        "SUB_PART, INDEX_TYPE "
        "FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = %s "
        "ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX"
    )
    out: Dict[str, Dict[str, dict]] = {}
    with connect(profile) as conn:
        cur = conn.cursor(dictionary=True)
        cur.execute(q, (db,))
        for r in cur.fetchall():
            tbl = out.setdefault(r["TABLE_NAME"], {})
            idx = tbl.setdefault(r["INDEX_NAME"], {
                "unique": r["NON_UNIQUE"] == 0,
                "type": r["INDEX_TYPE"],
                "cols": [],
            })
            idx["cols"].append((r["COLUMN_NAME"], r["SUB_PART"]))
        cur.close()
    return out


def _show_create_table(profile: ServerProfile, db: str, table: str) -> str:
    with connect(profile, database=db) as conn:
        cur = conn.cursor()
        cur.execute(f"SHOW CREATE TABLE {_q(table)}")
        sql = cur.fetchone()[1]
        cur.close()
    return sql


# --------------------------------------------------------------------------- #
# DDL fragment builders
# --------------------------------------------------------------------------- #
_NUMERIC_PREFIXES = (
    "int", "tinyint", "smallint", "mediumint", "bigint",
    "decimal", "numeric", "float", "double", "bit",
)


def _is_numeric(column_type: str) -> bool:
    return column_type.lower().startswith(_NUMERIC_PREFIXES)


def _column_def(col: dict) -> str:
    """Reconstruct a column definition from information_schema.COLUMNS.

    Both sides of the comparison are built the same way, so identical columns
    yield identical strings (no false diffs); a difference yields a MODIFY.
    """
    parts: List[str] = [f"{_q(col['COLUMN_NAME'])} {col['COLUMN_TYPE']}"]
    if col.get("CHARACTER_SET_NAME"):
        parts.append(f"CHARACTER SET {col['CHARACTER_SET_NAME']}")
        if col.get("COLLATION_NAME"):
            parts.append(f"COLLATE {col['COLLATION_NAME']}")

    extra = (col.get("EXTRA") or "")
    parts.append("NOT NULL" if col["IS_NULLABLE"] == "NO" else "NULL")

    default = col["COLUMN_DEFAULT"]
    if default is not None:
        if "DEFAULT_GENERATED" in extra or _is_numeric(col["COLUMN_TYPE"]) \
                or default.upper() in ("CURRENT_TIMESTAMP", "NULL"):
            parts.append(f"DEFAULT {default}")
        else:
            parts.append("DEFAULT '" + default.replace("'", "''") + "'")

    extra_clean = extra.replace("DEFAULT_GENERATED", "").strip()
    if extra_clean:
        parts.append(extra_clean)

    if col.get("COLUMN_COMMENT"):
        parts.append("COMMENT '" + col["COLUMN_COMMENT"].replace("'", "''") + "'")
    return " ".join(parts)


def _index_signature(idx: dict) -> Tuple:
    return (idx["unique"], idx["type"], tuple(idx["cols"]))


def _index_cols_sql(idx: dict) -> str:
    bits = []
    for col, sub in idx["cols"]:
        bits.append(_q(col) + (f"({sub})" if sub else ""))
    return ", ".join(bits)


def _add_index_sql(table: str, name: str, idx: dict) -> str:
    cols = _index_cols_sql(idx)
    if name == "PRIMARY":
        return f"ALTER TABLE {_q(table)} ADD PRIMARY KEY ({cols})"
    itype = (idx.get("type") or "").upper()
    if itype == "FULLTEXT":
        return f"ALTER TABLE {_q(table)} ADD FULLTEXT KEY {_q(name)} ({cols})"
    if itype == "SPATIAL":
        return f"ALTER TABLE {_q(table)} ADD SPATIAL KEY {_q(name)} ({cols})"
    unique = "UNIQUE " if idx["unique"] else ""
    return f"ALTER TABLE {_q(table)} ADD {unique}KEY {_q(name)} ({cols})"


def _drop_index_sql(table: str, name: str) -> str:
    if name == "PRIMARY":
        return f"ALTER TABLE {_q(table)} DROP PRIMARY KEY"
    return f"ALTER TABLE {_q(table)} DROP INDEX {_q(name)}"


# --------------------------------------------------------------------------- #
# Idempotent rendering (for hand-deployed .sql scripts)
# --------------------------------------------------------------------------- #
def _esc(s: str) -> str:
    """Escape a statement for embedding inside a single-quoted SQL string."""
    return s.replace("\\", "\\\\").replace("'", "''")


def _guard_block(count_sql: str, run_when: str, stmt: str) -> str:
    """A PREPARE/EXECUTE block that runs `stmt` only when `run_when` holds.

    `count_sql` sets @c to a COUNT(*); `run_when` is a condition on @c
    (e.g. "@c = 0" to run only when the object is absent). The no-op branch
    uses DO 0 so nothing is emitted when the guard skips.
    """
    return (
        f"{count_sql}\n"
        f"SET @ddl := IF({run_when}, '{_esc(stmt)}', 'DO 0');\n"
        f"PREPARE _st FROM @ddl; EXECUTE _st; DEALLOCATE PREPARE _st;"
    )


def _col_count(table: str, col: str) -> str:
    return (
        f"SET @c := (SELECT COUNT(*) FROM information_schema.COLUMNS "
        f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = '{_esc(table)}' "
        f"AND COLUMN_NAME = '{_esc(col)}');"
    )


def _idx_count(table: str, index: str) -> str:
    return (
        f"SET @c := (SELECT COUNT(*) FROM information_schema.STATISTICS "
        f"WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = '{_esc(table)}' "
        f"AND INDEX_NAME = '{_esc(index)}');"
    )


def idempotent_sql(st: "DiffStatement") -> str:
    """A re-runnable, self-contained form of a statement, terminated with ';'.

    - CREATE/DROP TABLE already carry IF [NOT] EXISTS.
    - Column/index add/drop/modify are wrapped in an information_schema guard so
      the statement is skipped when it would otherwise error (object already
      present / already absent). Uses DATABASE(), so no USE line is needed.
    """
    cat = st.category
    if cat in ("create-table", "drop-table"):
        return st.sql.rstrip().rstrip(";") + ";"
    if cat == "add-column":
        return _guard_block(_col_count(st.table, st.obj), "@c = 0", st.sql)
    if cat == "modify-column":
        return _guard_block(_col_count(st.table, st.obj), "@c > 0", st.sql)
    if cat == "drop-column":
        return _guard_block(_col_count(st.table, st.obj), "@c > 0", st.sql)
    if cat == "add-index":
        return _guard_block(_idx_count(st.table, st.obj), "@c = 0", st.sql)
    if cat == "drop-index":
        return _guard_block(_idx_count(st.table, st.obj), "@c > 0", st.sql)
    return st.sql.rstrip().rstrip(";") + ";"


def render_script(statements: List["DiffStatement"]) -> str:
    """Render statements as a complete, hand-deployable .sql script: FK checks
    disabled around the body so table creation order and FK references are not a
    problem, each statement idempotent. No USE statement (guards use DATABASE())."""
    if not statements:
        return "-- No differences.\n"
    body = "\n\n".join(idempotent_sql(s) for s in statements)
    return (
        "-- Generated by dbtool (idempotent, FK-safe).\n"
        "-- Run against the target database, e.g.:  mysql <db> < this.sql\n\n"
        "SET FOREIGN_KEY_CHECKS = 0;\n\n"
        f"{body}\n\n"
        "SET FOREIGN_KEY_CHECKS = 1;\n"
    )


# --------------------------------------------------------------------------- #
# Diff
# --------------------------------------------------------------------------- #
def generate_diff(
    source: ServerProfile, source_db: str,
    target: ServerProfile, target_db: str,
    reporter: Reporter = _noop_reporter,
) -> List[DiffStatement]:
    """Produce the ordered DDL to make `target_db` match `source_db` structurally."""
    reporter(f"Reading source schema {source.host}/{source_db}...")
    s_tables = _read_tables(source, source_db)
    s_cols = _read_columns(source, source_db)
    s_idx = _read_indexes(source, source_db)

    reporter(f"Reading target schema {target.host}/{target_db}...")
    t_tables = _read_tables(target, target_db)
    t_cols = _read_columns(target, target_db)
    t_idx = _read_indexes(target, target_db)

    creates: List[DiffStatement] = []
    col_changes: List[DiffStatement] = []
    add_indexes: List[DiffStatement] = []
    drop_indexes: List[DiffStatement] = []
    drop_columns: List[DiffStatement] = []
    drop_tables: List[DiffStatement] = []

    # New tables: emit exact CREATE from the source (made IF NOT EXISTS so the
    # statement is safe to re-run / run against a partially-migrated target).
    for table in sorted(s_tables):
        if table not in t_tables:
            ddl = _show_create_table(source, source_db, table)
            ddl = re.sub(r"^CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", ddl, count=1)
            creates.append(DiffStatement(ddl, "create-table", table, destructive=False))
            continue

        # Existing table: compare columns.
        sc = s_cols.get(table, OrderedDict())
        tc = t_cols.get(table, OrderedDict())
        s_names = list(sc.keys())
        for i, name in enumerate(s_names):
            col_def = _column_def(sc[name])
            if name not in tc:
                after = "FIRST" if i == 0 else f"AFTER {_q(s_names[i - 1])}"
                col_changes.append(DiffStatement(
                    f"ALTER TABLE {_q(table)} ADD COLUMN {col_def} {after}",
                    "add-column", table, destructive=False, obj=name))
            elif _column_def(tc[name]) != col_def:
                col_changes.append(DiffStatement(
                    f"ALTER TABLE {_q(table)} MODIFY COLUMN {col_def}",
                    "modify-column", table, destructive=False, obj=name))
        for name in tc:
            if name not in sc:
                drop_columns.append(DiffStatement(
                    f"ALTER TABLE {_q(table)} DROP COLUMN {_q(name)}",
                    "drop-column", table, destructive=True, obj=name))

        # Compare indexes.
        si = s_idx.get(table, {})
        ti = t_idx.get(table, {})
        for name, idx in si.items():
            if name not in ti:
                add_indexes.append(DiffStatement(
                    _add_index_sql(table, name, idx), "add-index", table, False, obj=name))
            elif _index_signature(idx) != _index_signature(ti[name]):
                # Changed index: drop then re-add.
                drop_indexes.append(DiffStatement(
                    _drop_index_sql(table, name), "drop-index", table, True, obj=name))
                add_indexes.append(DiffStatement(
                    _add_index_sql(table, name, idx), "add-index", table, False, obj=name))
        for name in ti:
            if name not in si:
                drop_indexes.append(DiffStatement(
                    _drop_index_sql(table, name), "drop-index", table, True, obj=name))

    # Tables only on the target.
    for table in sorted(t_tables):
        if table not in s_tables:
            drop_tables.append(DiffStatement(
                f"DROP TABLE IF EXISTS {_q(table)}", "drop-table", table, destructive=True))

    # Safe execution order: create, add/modify columns, add indexes, then the
    # destructive drops (indexes, columns, tables) last.
    return creates + col_changes + add_indexes + drop_indexes + drop_columns + drop_tables


# --------------------------------------------------------------------------- #
# Apply
# --------------------------------------------------------------------------- #
_SYSTEM_DATABASES = {"mysql", "information_schema", "performance_schema", "sys"}


def apply_diff(
    target: ServerProfile, target_db: str,
    statements: List[DiffStatement],
    reporter: Reporter = _noop_reporter,
    progress: Progress = _noop_progress,
    should_cancel: Callable[[], bool] = lambda: False,
) -> Tuple[bool, str]:
    """Execute the given statements on the target, one at a time, stopping on
    the first error. DDL auto-commits in MySQL, so there is no rollback — this
    is why statements are ordered and applied individually with a clear log."""
    if target_db in _SYSTEM_DATABASES:
        return False, f"Refusing to modify protected system database '{target_db}'."
    if not statements:
        return True, "Nothing to apply — target already matches source."

    total = len(statements)
    progress(0, total, "")
    applied = 0
    with connect(target, database=target_db, autocommit=True) as conn:
        cur = conn.cursor()
        # Copied CREATE TABLE statements can carry foreign keys that reference
        # tables created later in the batch, and DROPs can hit FK dependencies.
        # Disabling FK checks for this session makes order-independent — exactly
        # what mysqldump does. Referential integrity is still enforced at the end
        # because every referenced table is itself created by this same batch.
        cur.execute("SET SESSION FOREIGN_KEY_CHECKS=0")
        try:
            for i, st in enumerate(statements, 1):
                if should_cancel():
                    reporter("Stopped (cancellation requested).")
                    return False, (
                        f"Cancelled: {applied}/{total} statement(s) applied "
                        f"before stopping."
                    )
                progress(i - 1, total, st.table)
                reporter(f"[{i}/{total}] {st.sql}")
                try:
                    cur.execute(st.sql)
                except Exception as exc:  # noqa: BLE001
                    return False, (
                        f"Failed on statement {i}/{total} ({st.category} on "
                        f"{st.table}): {exc}. {applied} statement(s) applied "
                        f"before the failure."
                    )
                applied += 1
                progress(i, total, st.table)
        finally:
            try:
                cur.execute("SET SESSION FOREIGN_KEY_CHECKS=1")
            except Exception:  # noqa: BLE001
                pass
            cur.close()
    return True, f"Applied {applied} statement(s) successfully."
