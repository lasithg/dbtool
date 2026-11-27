"""
Run a SQL script/file against one or more databases on a single server.

The script is split into individual statements (honouring quotes, comments and
DELIMITER blocks) and executed one at a time through the MySQL connector, so we
can report each statement's outcome — success, affected/returned rows, and any
warnings — per database. This gives a detailed execution log instead of a single
pass/fail, and needs no mysql client binary.

Runs every selected database (does not stop at the first failure between
databases, so one bad database doesn't hide the rest); within a database it
stops at the first failing statement, like the mysql shell.
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass
from typing import Callable, List, Tuple

from .config import ServerProfile
from .connection import connect

Reporter = Callable[[str], None]
Progress = Callable[[int, int, str], None]


def _noop_reporter(msg: str) -> None:
    pass


def _noop_progress(done: int, total: int, current: str) -> None:
    pass


# --------------------------------------------------------------------------- #
# Statement splitting
# --------------------------------------------------------------------------- #
_DELIM_RE = re.compile(r"[ \t]*DELIMITER[ \t]+(\S+)[ \t]*\r?\n", re.IGNORECASE)


def split_statements(sql: str) -> List[str]:
    """Split a SQL script into individual statements.

    Handles ' " ` quoting (with doubled- and backslash-escapes), -- , # and
    /* */ comments, and DELIMITER directives (for stored routines). Returns
    statements with surrounding whitespace trimmed; empty / comment-only pieces
    are dropped.
    """
    statements: List[str] = []
    delimiter = ";"
    buf: List[str] = []
    i, n = 0, len(sql)
    line_start = True

    def flush() -> None:
        s = "".join(buf).strip()
        if s and _has_executable_sql(s):
            statements.append(s)
        buf.clear()

    while i < n:
        # DELIMITER directive: only meaningful at the start of a line with no
        # pending statement text.
        if line_start and not "".join(buf).strip():
            m = _DELIM_RE.match(sql, i)
            if m:
                delimiter = m.group(1)
                i = m.end()
                line_start = True
                buf.clear()
                continue

        ch = sql[i]

        # Line comments.
        if sql.startswith("-- ", i) or (ch == "-" and sql[i:i + 2] == "--" and i + 2 >= n):
            j = sql.find("\n", i)
            j = n if j == -1 else j
            buf.append(sql[i:j])
            i = j
            continue
        if ch == "#":
            j = sql.find("\n", i)
            j = n if j == -1 else j
            buf.append(sql[i:j])
            i = j
            continue
        # Block comment.
        if ch == "/" and sql[i:i + 2] == "/*":
            j = sql.find("*/", i + 2)
            j = n if j == -1 else j + 2
            buf.append(sql[i:j])
            i = j
            continue
        # Quoted string / identifier.
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            i += 1
            while i < n:
                c = sql[i]
                if c == "\\" and quote != "`" and i + 1 < n:
                    buf.append(sql[i:i + 2])
                    i += 2
                    continue
                if c == quote:
                    if i + 1 < n and sql[i + 1] == quote:   # doubled quote
                        buf.append(c + c)
                        i += 2
                        continue
                    buf.append(c)
                    i += 1
                    break
                buf.append(c)
                i += 1
            line_start = False
            continue
        # Statement delimiter.
        if sql.startswith(delimiter, i):
            flush()
            i += len(delimiter)
            line_start = False
            continue

        buf.append(ch)
        line_start = ch == "\n"
        i += 1

    flush()
    return statements


def _has_executable_sql(stmt: str) -> bool:
    """True if `stmt` has SQL left after stripping comments (not comment-only)."""
    s = re.sub(r"/\*.*?\*/", "", stmt, flags=re.S)
    s = re.sub(r"(?m)(^|\s)--[^\n]*", " ", s)
    s = re.sub(r"(?m)(^|\s)#[^\n]*", " ", s)
    return bool(s.strip())


def _preview(stmt: str, limit: int = 120) -> str:
    one = re.sub(r"\s+", " ", stmt).strip()
    return one if len(one) <= limit else one[:limit - 1] + "…"


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #
@dataclass
class DbResult:
    database: str
    ok: bool
    error: str = ""
    statements: int = 0        # statements executed successfully
    warnings: int = 0          # total warnings across statements

    def to_dict(self) -> dict:
        return {
            "database": self.database, "ok": self.ok, "error": self.error,
            "statements": self.statements, "warnings": self.warnings,
        }


def _run_on_one_db(
    profile: ServerProfile, db: str, statements: List[str],
    reporter: Reporter, should_cancel: Callable[[], bool],
) -> DbResult:
    executed = 0
    warn_total = 0
    with connect(profile, database=db, autocommit=True) as conn, \
            warnings.catch_warnings():
        # We read SQL warnings explicitly via fetchwarnings(); silence the
        # connector's duplicate Python-level UserWarning for each one.
        warnings.simplefilter("ignore")
        conn.get_warnings = True
        cur = conn.cursor()
        try:
            for idx, stmt in enumerate(statements, 1):
                if should_cancel():
                    reporter(f"    {db}: stopped at statement {idx}/{len(statements)} "
                             f"(cancellation requested).")
                    cur.close()
                    return DbResult(db, False, "Cancelled.", executed, warn_total)
                preview = _preview(stmt)
                try:
                    cur.execute(stmt)
                    if cur.with_rows:
                        rows = cur.fetchall()
                        info = f"{len(rows)} row(s) returned"
                    else:
                        rc = cur.rowcount
                        info = f"{rc} row(s) affected" if rc is not None and rc >= 0 else "ok"
                    warns = cur.fetchwarnings() or []
                    # Drain any extra result sets (e.g. from CALL).
                    try:
                        while cur.nextset():
                            pass
                    except Exception:  # noqa: BLE001
                        pass
                    executed += 1
                    if warns:
                        warn_total += len(warns)
                        reporter(f"    [{idx}] WARN {preview} -- {info}, "
                                 f"{len(warns)} warning(s)")
                        for lvl, code, msg in warns[:5]:
                            reporter(f"         {lvl} {code}: {msg}")
                    else:
                        reporter(f"    [{idx}] OK   {preview} -- {info}")
                except Exception as exc:  # noqa: BLE001
                    reporter(f"    [{idx}] ERR  {preview} -- {exc}")
                    cur.close()
                    return DbResult(db, False, str(exc), executed, warn_total)
        finally:
            try:
                cur.close()
            except Exception:  # noqa: BLE001
                pass
    tail = f"{executed} statement(s)"
    if warn_total:
        tail += f", {warn_total} warning(s)"
    reporter(f"    {db}: OK ({tail})")
    return DbResult(db, True, "", executed, warn_total)


def run_script_on_databases(
    profile: ServerProfile,
    databases: List[str],
    sql_text: str,
    reporter: Reporter = _noop_reporter,
    progress: Progress = _noop_progress,
    stop_on_error: bool = False,
    should_cancel: Callable[[], bool] = lambda: False,
) -> Tuple[bool, str, List[DbResult]]:
    """Execute `sql_text` against each database in `databases` on `profile`.

    Returns (all_ok, summary, per_database_results).
    """
    if not databases:
        return False, "No databases selected.", []
    if not sql_text.strip():
        return False, "SQL script is empty.", []

    statements = split_statements(sql_text)
    if not statements:
        return False, "No executable statements found in the script.", []

    total = len(databases)
    reporter(f"Parsed {len(statements)} statement(s); running on {total} database(s).")
    progress(0, total, "")
    results: List[DbResult] = []
    failures = 0
    cancelled = False

    for i, db in enumerate(databases, 1):
        if should_cancel():
            cancelled = True
            reporter(f"Stopped before {db} (cancellation requested).")
            break
        progress(i - 1, total, db)
        reporter(f"[{i}/{total}] {db}: running {len(statements)} statement(s)...")
        try:
            res = _run_on_one_db(profile, db, statements, reporter, should_cancel)
        except Exception as exc:  # noqa: BLE001 — connection-level failure
            res = DbResult(db, False, f"{type(exc).__name__}: {exc}")
            reporter(f"    {db}: FAILED - {res.error}")
        results.append(res)
        if not res.ok:
            failures += 1
            if res.error == "Cancelled.":
                cancelled = True
                break
            if stop_on_error:
                progress(i, total, db)
                break
        progress(i, total, db)

    ran = len(results)
    ok = failures == 0 and not cancelled
    succeeded = sum(1 for r in results if r.ok)
    total_warnings = sum(r.warnings for r in results)
    detail = f"{succeeded}/{total} database(s) succeeded"
    if failures:
        detail += f", {failures} failed"
    if total_warnings:
        detail += f", {total_warnings} warning(s)"
    if cancelled:
        detail += f" (stopped; {total - ran} not run)"
    elif stop_on_error and failures and ran < total:
        detail += f" (stopped early; {total - ran} not run)"
    return ok, detail, results
