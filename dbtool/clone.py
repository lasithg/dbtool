"""
Database clone / copy engine.

Supports copying a database from one MySQL server to another (or to a different
database on the same server), with three strategies tuned for large databases:

  streaming : mysqldump (source)  ->  pipe  ->  mysql (target)
              No intermediate file. Consistent InnoDB snapshot via
              --single-transaction, streamed row-by-row with --quick.
              Best general-purpose choice for large, server-to-server copies.

  tab       : mysqldump --tab writes one .sql (schema) + one .txt (TSV data)
              file per table, then the schema is loaded and mysqlimport bulk
              loads the .txt files. Fastest for very large databases, but the
              dump files land on the machine running this tool and the source
              server needs FILE privilege.

  native    : pure-Python chunked copy using mysql-connector. Reads the source
              schema, recreates it on the target, then copies rows in batches.
              No external binaries needed; slower, but fully portable and works
              when the mysql client tools are unavailable.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from .config import CloneDefaults, ServerProfile, resolve_password
from .connection import base_client_args, child_env, client_binary, connect
from . import basic_ops
from .utils import human_bytes, human_duration

# Progress callback: (message: str) -> None
Reporter = Callable[[str], None]
# Structured progress callback: (done, total, current_table) -> None
Progress = Callable[[int, int, str], None]


def _default_reporter(msg: str) -> None:
    print(msg, flush=True)


def _noop_progress(done: int, total: int, current: str) -> None:
    pass


def _dumpable_count(profile: ServerProfile, database: str, exclude) -> int:
    """Count tables + views in a schema (minus excludes) for progress totals.

    A single lightweight information_schema query — run once before the copy,
    so it adds nothing measurable to the transfer time.
    """
    q = "SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s"
    with connect(profile) as conn:
        cur = conn.cursor()
        cur.execute(q, (database,))
        total = int(cur.fetchone()[0] or 0)
        cur.close()
    return max(0, total - len({t.strip() for t in (exclude or []) if t.strip()}))


# mysqldump --verbose prints one such line to stderr per object it dumps.
_DUMP_TABLE_RE = re.compile(r"Retrieving table structure for table\s+(.+?)\.\.\.")


# Host substrings that indicate a managed database service where server-side
# file dumping (mysqldump --tab) is not possible.
_MANAGED_HOST_MARKERS = ("rds.amazonaws.com", ".rds.", "aurora", "cloudsql", "azure")


def _looks_managed(host: str) -> bool:
    h = (host or "").lower()
    return any(marker in h for marker in _MANAGED_HOST_MARKERS)


@dataclass
class CloneResult:
    strategy: str
    source_db: str
    target_db: str
    duration_seconds: float
    ok: bool
    detail: str = ""


def _password(profile: ServerProfile) -> str:
    pwd = resolve_password(profile)
    if not pwd:
        import getpass

        pwd = getpass.getpass(f"Password for {profile.user}@{profile.host}: ")
    return pwd


# Flags that make mysqldump work against managed instances (Amazon RDS,
# Aurora, Cloud SQL, etc.) where the user lacks RELOAD / PROCESS / SUPER:
#   --single-transaction  consistent InnoDB snapshot without FLUSH/locks
#   --skip-lock-tables    never take table locks (no RELOAD needed)
#   --no-tablespaces      don't query INFORMATION_SCHEMA.FILES (needs PROCESS)
#   --set-gtid-purged=OFF don't emit GTID_PURGED (needs privileges; breaks load)
RDS_SAFE_FLAGS = [
    "--skip-lock-tables",
    "--no-tablespaces",
    "--set-gtid-purged=OFF",
]


def _ignore_table_args(database: str, exclude: Optional[List[str]]) -> List[str]:
    """Build --ignore-table=db.table flags. Excludes structure AND data."""
    args: List[str] = []
    for table in exclude or []:
        table = table.strip()
        if table:
            args.append(f"--ignore-table={database}.{table}")
    return args


def _mysqldump_source_args(
    profile: ServerProfile,
    database: str,
    defaults: CloneDefaults,
    exclude: Optional[List[str]] = None,
    verbose: bool = False,
) -> List[str]:
    args = [client_binary(profile, "mysqldump")]
    args += base_client_args(profile)
    if verbose:
        # Emits one "Retrieving table structure for table X..." line per table
        # to stderr, which we parse for progress. No effect on dump speed.
        args.append("--verbose")
    if defaults.single_transaction:
        args.append("--single-transaction")
    args += RDS_SAFE_FLAGS
    if defaults.quick:
        args.append("--quick")
    if defaults.compress:
        args.append("--compress")
    args += _ignore_table_args(database, exclude)
    # Routines, triggers and events travel with the data.
    args += ["--routines", "--triggers", "--events", "--default-character-set=utf8mb4"]
    args.append(database)
    return args


def _prepare_target_db(
    target: ServerProfile, target_db: str, drop_existing: bool, reporter: Reporter
) -> None:
    if basic_ops.database_exists(target, target_db):
        if drop_existing:
            reporter(f"  Dropping existing target database '{target_db}'...")
            basic_ops.drop_database(target, target_db)
            basic_ops.create_database(target, target_db)
        # else: keep it; dump will create/replace tables as needed.
    else:
        reporter(f"  Creating target database '{target_db}'...")
        basic_ops.create_database(target, target_db)


# --------------------------------------------------------------------------- #
# Strategy: streaming (mysqldump | mysql)
# --------------------------------------------------------------------------- #
def clone_streaming(
    source: ServerProfile,
    target: ServerProfile,
    source_db: str,
    target_db: str,
    defaults: CloneDefaults,
    drop_existing: bool = False,
    reporter: Reporter = _default_reporter,
    exclude: Optional[List[str]] = None,
    progress: Progress = _noop_progress,
    should_cancel: Callable[[], bool] = lambda: False,
) -> CloneResult:
    start = time.time()
    src_pwd = _password(source)
    tgt_pwd = _password(target)

    _prepare_target_db(target, target_db, drop_existing, reporter)

    # Table progress is opt-in (a real progress callback was supplied). When on,
    # add --verbose so mysqldump reports each table on stderr; that stderr is
    # then drained concurrently by a reader thread (required: an undrained
    # --verbose stderr pipe can fill and stall the dump).
    track = progress is not _noop_progress
    total = 0
    if track:
        try:
            total = _dumpable_count(source, source_db, exclude)
        except Exception:  # noqa: BLE001 — progress is best-effort, never fatal
            total = 0
        progress(0, total, "")

    dump_cmd = _mysqldump_source_args(source, source_db, defaults, exclude, verbose=track)
    if exclude:
        reporter(f"  Excluding {len(exclude)} table(s): {', '.join(exclude)}")
    load_cmd = [client_binary(target, "mysql")]
    load_cmd += base_client_args(target)
    if defaults.compress:
        load_cmd.append("--compress")
    load_cmd += ["--default-character-set=utf8mb4", target_db]

    reporter(f"  Streaming {source.host}/{source_db} -> {target.host}/{target_db}")

    # Pipe dump stdout directly into the loader's stdin. Neither side buffers
    # the whole dump in memory or on disk.
    dumper = subprocess.Popen(
        dump_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=child_env(src_pwd),
    )
    loader = subprocess.Popen(
        load_cmd, stdin=dumper.stdout, stderr=subprocess.PIPE,
        env=child_env(tgt_pwd),
    )
    # Allow dumper to receive SIGPIPE if loader exits.
    if dumper.stdout:
        dumper.stdout.close()

    # Drain mysqldump's stderr on a thread: parse progress lines and keep the
    # full text for error reporting. This runs regardless of `track` so the
    # stderr pipe never blocks the dump.
    dump_err_lines: List[bytes] = []

    def read_dump_stderr() -> None:
        done = 0
        if not dumper.stderr:
            return
        for raw in iter(dumper.stderr.readline, b""):
            dump_err_lines.append(raw)
            if track:
                m = _DUMP_TABLE_RE.search(raw.decode(errors="replace"))
                if m:
                    done += 1
                    table = m.group(1).strip().strip("`")
                    progress(done, total, table)

    err_thread = threading.Thread(target=read_dump_stderr, daemon=True)
    err_thread.start()

    # Drain the loader's stderr on a thread too, so we can poll for cancellation
    # instead of blocking on communicate() — and so the loader stderr pipe can't
    # fill and stall the load.
    loader_err_chunks: List[bytes] = []

    def read_loader_stderr() -> None:
        if loader.stderr:
            for raw in iter(loader.stderr.readline, b""):
                loader_err_chunks.append(raw)

    loader_thread = threading.Thread(target=read_loader_stderr, daemon=True)
    loader_thread.start()

    # Poll until the loader exits, checking for a cancellation request. On
    # cancel, terminate both ends of the pipe (the copy is abandoned; the target
    # may be partially written — same as any interrupted load).
    cancelled = False
    while loader.poll() is None:
        if should_cancel():
            cancelled = True
            reporter("  Stopping clone (cancellation requested)...")
            for p in (loader, dumper):
                try:
                    p.terminate()
                except Exception:  # noqa: BLE001
                    pass
            break
        time.sleep(0.3)

    loader.wait()
    dumper.wait()
    err_thread.join(timeout=5)
    loader_thread.join(timeout=5)
    dumper_err = b"".join(dump_err_lines)
    loader_err = b"".join(loader_err_chunks)

    duration = time.time() - start

    if cancelled:
        return CloneResult(
            "streaming", source_db, target_db, duration, False,
            f"Cancelled after {human_duration(duration)} — target "
            f"'{target_db}' may be partially copied.",
        )
    if dumper.returncode != 0:
        return CloneResult(
            "streaming", source_db, target_db, duration, False,
            f"mysqldump failed: {dumper_err.decode(errors='replace').strip()}",
        )
    if loader.returncode != 0:
        return CloneResult(
            "streaming", source_db, target_db, duration, False,
            f"mysql load failed: {loader_err.decode(errors='replace').strip()}",
        )

    return CloneResult(
        "streaming", source_db, target_db, duration, True,
        f"Completed in {human_duration(duration)}",
    )


# --------------------------------------------------------------------------- #
# Strategy: tab (mysqldump --tab + mysqlimport)
# --------------------------------------------------------------------------- #
def clone_tab(
    source: ServerProfile,
    target: ServerProfile,
    source_db: str,
    target_db: str,
    defaults: CloneDefaults,
    drop_existing: bool = False,
    dump_dir: Optional[str] = None,
    keep_files: bool = False,
    reporter: Reporter = _default_reporter,
    exclude: Optional[List[str]] = None,
    progress: Progress = _noop_progress,
    should_cancel: Callable[[], bool] = lambda: False,
) -> CloneResult:
    start = time.time()
    src_pwd = _password(source)
    tgt_pwd = _password(target)

    # mysqldump --tab writes the .txt data files via SELECT ... INTO OUTFILE,
    # which run on the SOURCE SERVER's filesystem and need the FILE privilege.
    # Managed services (RDS, Aurora, Cloud SQL) allow neither, so 'tab' cannot
    # work there. Detect and fail early with a clear pointer to 'streaming'.
    if _looks_managed(source.host):
        return CloneResult(
            "tab", source_db, target_db, 0.0, False,
            f"'tab' strategy can't be used with the managed source host "
            f"'{source.host}': mysqldump --tab needs server-side file access "
            f"and the FILE privilege, which RDS/Aurora/Cloud SQL don't grant. "
            f"Use --strategy streaming instead.",
        )

    workdir = Path(dump_dir) if dump_dir else Path(tempfile.mkdtemp(prefix="dbclone_"))
    workdir.mkdir(parents=True, exist_ok=True)

    _prepare_target_db(target, target_db, drop_existing, reporter)

    reporter(f"  Dumping tables to {workdir} (--tab)...")
    if exclude:
        reporter(f"  Excluding {len(exclude)} table(s): {', '.join(exclude)}")
    dump_cmd = [client_binary(source, "mysqldump")]
    dump_cmd += base_client_args(source)
    if defaults.single_transaction:
        dump_cmd.append("--single-transaction")
    dump_cmd += RDS_SAFE_FLAGS
    dump_cmd += _ignore_table_args(source_db, exclude)
    dump_cmd += [
        f"--tab={workdir}",
        "--fields-terminated-by=\t",
        "--default-character-set=utf8mb4",
        source_db,
    ]
    proc = subprocess.run(dump_cmd, capture_output=True, env=child_env(src_pwd))
    if proc.returncode != 0:
        return CloneResult(
            "tab", source_db, target_db, time.time() - start, False,
            f"mysqldump --tab failed: {proc.stderr.decode(errors='replace').strip()}",
        )

    # Load table structures (*.sql), then bulk load data (*.txt).
    sql_files = sorted(workdir.glob("*.sql"))
    txt_files = sorted(workdir.glob("*.txt"))

    reporter(f"  Creating {len(sql_files)} table structure(s)...")
    mysql_bin = client_binary(target, "mysql")
    for sql_file in sql_files:
        if should_cancel():
            return CloneResult("tab", source_db, target_db, time.time() - start,
                               False, "Cancelled during schema load.")
        with sql_file.open("rb") as fh:
            load = subprocess.run(
                [mysql_bin, *base_client_args(target),
                 "--default-character-set=utf8mb4", target_db],
                stdin=fh, capture_output=True, env=child_env(tgt_pwd),
            )
        if load.returncode != 0:
            return CloneResult(
                "tab", source_db, target_db, time.time() - start, False,
                f"schema load failed for {sql_file.name}: "
                f"{load.stderr.decode(errors='replace').strip()}",
            )

    if txt_files:
        total = len(txt_files)
        progress(0, total, "")
        reporter(f"  Bulk importing {total} data file(s)...")
        import_cmd = [client_binary(target, "mysqlimport")]
        import_cmd += base_client_args(target)
        import_cmd += [
            "--verbose",
            "--local",
            "--fields-terminated-by=\t",
            "--default-character-set=utf8mb4",
            target_db,
            *[str(p) for p in txt_files],
        ]
        # Stream stdout: mysqlimport prints one summary line per table as it
        # finishes it (e.g. "db.tbl: Records: N  Deleted: 0 ..."), giving live
        # per-table progress from a single process (no per-file overhead).
        imp = subprocess.Popen(
            import_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=child_env(tgt_pwd),
        )
        done = 0
        for raw in iter(imp.stdout.readline, b""):
            line = raw.decode(errors="replace").strip()
            if not line:
                continue
            m = re.match(r"([^:]+):\s*Records:", line)
            if m:
                done += 1
                table = m.group(1).split(".")[-1]
                reporter(f"    imported {table} ({done}/{total})")
                progress(done, total, table)
        imp_err = imp.stderr.read() if imp.stderr else b""
        imp.wait()
        if imp.returncode != 0:
            return CloneResult(
                "tab", source_db, target_db, time.time() - start, False,
                f"mysqlimport failed: {imp_err.decode(errors='replace').strip()}",
            )

    if not keep_files and not dump_dir:
        for f in workdir.glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            workdir.rmdir()
        except OSError:
            pass

    duration = time.time() - start
    return CloneResult(
        "tab", source_db, target_db, duration, True,
        f"Completed in {human_duration(duration)}",
    )


# --------------------------------------------------------------------------- #
# Strategy: native (pure Python chunked copy)
# --------------------------------------------------------------------------- #
def _quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def clone_native(
    source: ServerProfile,
    target: ServerProfile,
    source_db: str,
    target_db: str,
    defaults: CloneDefaults,
    drop_existing: bool = False,
    reporter: Reporter = _default_reporter,
    exclude: Optional[List[str]] = None,
    progress: Progress = _noop_progress,
    should_cancel: Callable[[], bool] = lambda: False,
) -> CloneResult:
    start = time.time()
    batch_size = max(100, defaults.batch_size)

    _prepare_target_db(target, target_db, drop_existing, reporter)

    excluded = {t.strip() for t in (exclude or []) if t.strip()}
    tables = [
        t["TABLE_NAME"] for t in basic_ops.list_tables(source, source_db)
        if t["TABLE_NAME"] not in excluded
    ]
    reporter(f"  Copying {len(tables)} table(s) natively (batch={batch_size})...")
    if excluded:
        reporter(f"  Excluding {len(excluded)} table(s): {', '.join(sorted(excluded))}")
    total = len(tables)
    progress(0, total, "")

    with connect(source, database=source_db) as sconn, \
            connect(target, database=target_db, autocommit=False) as tconn:
        scur = sconn.cursor()
        tcur = tconn.cursor()

        # Speed up bulk load: relax constraint checks during copy.
        tcur.execute("SET FOREIGN_KEY_CHECKS=0")
        tcur.execute("SET UNIQUE_CHECKS=0")

        for idx, table in enumerate(tables, start=1):
            if should_cancel():
                tconn.commit()
                return CloneResult("native", source_db, target_db,
                                   time.time() - start, False,
                                   f"Cancelled after {idx - 1}/{total} table(s).")
            progress(idx - 1, total, table)
            qt = _quote(table)
            # Recreate table structure exactly.
            scur.execute(f"SHOW CREATE TABLE {qt}")
            create_sql = scur.fetchone()[1]
            tcur.execute(f"DROP TABLE IF EXISTS {qt}")
            tcur.execute(create_sql)

            # Stream rows in batches.
            scur.execute(f"SELECT * FROM {qt}")
            col_count = len(scur.description)
            placeholders = ",".join(["%s"] * col_count)
            insert_sql = f"INSERT INTO {qt} VALUES ({placeholders})"

            copied = 0
            while True:
                rows = scur.fetchmany(batch_size)
                if not rows:
                    break
                tcur.executemany(insert_sql, rows)
                copied += len(rows)
            tconn.commit()
            reporter(f"    {table}: {copied:,} rows")
            progress(idx, total, table)

        tcur.execute("SET FOREIGN_KEY_CHECKS=1")
        tcur.execute("SET UNIQUE_CHECKS=1")
        tconn.commit()
        scur.close()
        tcur.close()

    duration = time.time() - start
    return CloneResult(
        "native", source_db, target_db, duration, True,
        f"Completed in {human_duration(duration)}",
    )


# --------------------------------------------------------------------------- #
# Dispatcher
# --------------------------------------------------------------------------- #
def clone_database(
    source: ServerProfile,
    target: ServerProfile,
    source_db: str,
    target_db: Optional[str],
    defaults: CloneDefaults,
    strategy: Optional[str] = None,
    drop_existing: bool = False,
    reporter: Reporter = _default_reporter,
    exclude: Optional[List[str]] = None,
    progress: Progress = _noop_progress,
    should_cancel: Callable[[], bool] = lambda: False,
    **kwargs,
) -> CloneResult:
    target_db = target_db or source_db
    strategy = (strategy or defaults.strategy).lower()

    # Guard against copying onto itself.
    same_server = (
        source.host == target.host and int(source.port) == int(target.port)
    )
    if same_server and source_db == target_db:
        return CloneResult(
            strategy, source_db, target_db, 0.0, False,
            "Source and target are the same database on the same server.",
        )

    if not basic_ops.database_exists(source, source_db):
        return CloneResult(
            strategy, source_db, target_db, 0.0, False,
            f"Source database '{source_db}' does not exist.",
        )

    rows, size = basic_ops.database_size(source, source_db)
    reporter(
        f"Cloning '{source_db}' (~{rows:,} rows, {human_bytes(size)}) "
        f"using '{strategy}' strategy"
    )

    if strategy == "streaming":
        return clone_streaming(
            source, target, source_db, target_db, defaults, drop_existing, reporter,
            exclude=exclude, progress=progress, should_cancel=should_cancel,
        )
    if strategy == "tab":
        return clone_tab(
            source, target, source_db, target_db, defaults, drop_existing,
            dump_dir=kwargs.get("dump_dir"),
            keep_files=kwargs.get("keep_files", False),
            reporter=reporter,
            exclude=exclude, progress=progress, should_cancel=should_cancel,
        )
    if strategy == "native":
        return clone_native(
            source, target, source_db, target_db, defaults, drop_existing, reporter,
            exclude=exclude, progress=progress, should_cancel=should_cancel,
        )
    return CloneResult(
        strategy, source_db, target_db, 0.0, False,
        f"Unknown strategy '{strategy}'. Use streaming | tab | native.",
    )
