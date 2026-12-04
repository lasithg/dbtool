# dbtool — MySQL manipulation & server-to-server copy

A small Python CLI for everyday MySQL tasks, built around one headline feature:
**cloning a database from one server to another**, with strategies tuned for
large databases.

## Features

- List servers, databases, and tables (with row-count and size estimates)
- Create / drop databases, run arbitrary SQL
- **Clone a database across servers** with three selectable strategies:
  - `streaming` — `mysqldump | mysql` pipe; no intermediate file, consistent
    InnoDB snapshot. Best general choice for large, server-to-server copies.
  - `tab` — `mysqldump --tab` (raw TSV) + `mysqlimport`; fastest for very large
    databases (the approach in the reference notes). Needs local filesystem
    access to the dump directory and `FILE` privilege on the source.
  - `native` — pure-Python chunked copy via `mysql-connector`; no external
    binaries required, fully portable, slower.
- **Schema compare** (`dbtool diff`) — compare a source and target database and
  generate the DDL (`CREATE`/`ALTER`/`DROP`) needed on the target to match the
  source's structure (tables, columns, indexes). Additive/modify changes apply
  by default; destructive `DROP`s are opt-in.
- **Run a script across databases** (`dbtool run-script`) — run a SQL file or
  inline SQL against many databases on a server at once (pick databases or
  `--all`), with a per-database pass/fail report.
- **Web UI** (`dbtool serve`) — a local browser front-end over the same
  operations: browse servers/databases/tables, run SQL, create/drop databases,
  clone with a live progress log, and compare/sync schema.

## Install

```bash
pip install -r requirements.txt
# optional: install as a `dbtool` command
pip install -e .
```

The `streaming` and `tab` strategies shell out to the MySQL client tools
(`mysqldump`, `mysql`, `mysqlimport`). Make sure they are on your `PATH`, or set
`client_path` for the server in `config.yaml`. The `native` strategy needs no
external tools.

## Configure

```bash
copy config.example.yaml config.yaml   # Windows
# cp config.example.yaml config.yaml   # macOS/Linux
```

Edit `config.yaml` and define your servers. Passwords can be left blank and
supplied at the prompt, or via the `MYSQL_PWD` environment variable.
`config.yaml` is git-ignored.

## Usage

Run via `python main.py <command>` (or `dbtool <command>` if installed).

```bash
# connectivity & inspection
python main.py servers
python main.py ping prod
python main.py list-dbs prod
python main.py list-tables prod appdb

# manipulation
python main.py create-db staging appdb_copy
python main.py query prod "SELECT COUNT(*) FROM users" -d appdb
python main.py drop-db staging appdb_copy

# clone / copy  (the main feature)
# copy prod/appdb -> staging/appdb (same name)
python main.py clone prod appdb staging

# copy to a different target name, dropping any existing target first
python main.py clone prod appdb staging appdb_copy --drop-existing

# force a specific strategy for a huge database
python main.py clone prod bigdb staging --strategy tab --dump-dir D:/db_dump
python main.py clone prod bigdb staging --strategy streaming
```

### Choosing a strategy for large databases

| Situation | Recommended |
|-----------|-------------|
| Server-to-server, MySQL 5.7+ / 8.0, WAN or LAN | `streaming` (default) |
| Very large DB, both hosts reachable from this machine, want max speed | `tab` |
| No `mysql` client tools available, or exotic environment | `native` |

The `streaming` strategy uses `--single-transaction --quick --compress`, so it
takes a consistent snapshot without long table locks, streams rows instead of
buffering them in RAM, and compresses over the wire — the combination that
matters for big databases.

## Run a SQL script across databases

Run the same script/file against one or many databases on a server:

```bash
# inline SQL on specific databases
dbtool run-script prod "ALTER TABLE settings ADD COLUMN beta TINYINT DEFAULT 0" -d app1 -d app2

# a .sql file against every user database on the server
dbtool run-script prod -f migrations/2026_add_index.sql --all
```

The script is split into individual statements (honouring quotes, comments and
`DELIMITER` blocks for stored routines) and executed one at a time per database,
so the log shows **each statement's outcome** — `OK` / `WARN` / `ERR`, rows
affected or returned, and any warning text (e.g. `Note 1051: Unknown table`).
Every selected database runs (one bad database doesn't stop the rest); within a
database it stops at the first failing statement, like the mysql shell. Needs no
mysql client binary.

In the web UI, the **Script** tab lets you pick a server, tick databases (with a
**Select all** toggle), browse a `.sql` file or type SQL, and run — with live
per-database progress and a per-statement execution log. Because it runs the
full script against *each* selected database, it confirms the count first.

## Compare / sync schema

Generate the SQL to make a target database's structure match a source:

```bash
# preview only (additive + modify changes)
dbtool diff prod appdb staging appdb

# include destructive DROP statements in the preview
dbtool diff prod appdb staging appdb --include-destructive

# apply to the target (asks to confirm; add --include-destructive for DROPs)
dbtool diff prod appdb staging appdb --apply
```

It compares base tables, columns and indexes (incl. primary/unique keys) and
emits `CREATE TABLE` for missing tables, `ALTER TABLE ... ADD/MODIFY COLUMN`,
`ADD/DROP INDEX`, and `DROP` for objects only on the target. Foreign keys,
views, triggers and routines are out of scope.

In the web UI, the **Compare** tab shows the generated statements (destructive
ones highlighted and gated behind an "Include destructive" checkbox); **Apply to
target** runs them as a background job with per-statement progress, and
**Download .sql** saves the changes as a hand-deployable script.

### Hand-deployable (idempotent) scripts

The downloaded `.sql` (and `dbtool diff --idempotent`) is written to be run by
hand and re-run safely:

- wrapped in `SET FOREIGN_KEY_CHECKS = 0; … = 1;` so table order and foreign-key
  references never fail,
- `CREATE TABLE IF NOT EXISTS` / `DROP TABLE IF EXISTS`,
- column/index add/drop/modify guarded by an `information_schema` check
  (prepared statement), so each runs only when needed,
- **no `USE` statement** — the guards use `DATABASE()`, so the script applies to
  whichever database you run it against (`mysql <db> < diff.sql`).

```bash
dbtool diff prod appdb staging appdb --idempotent > migrate.sql
mysql -h staging-host -u user -p appdb < migrate.sql
```

Safety model:
- **Apply re-generates server-side.** The browser never sends SQL to execute —
  clicking Apply re-runs the comparison on the server and executes only the DDL
  it generates, filtered by the destructive opt-in.
- Statements run **one at a time, in a safe order** (creates → add/modify
  columns → add indexes → drop indexes → drop columns → drop tables), stopping
  at the first error and reporting how many applied.
- **No rollback.** MySQL DDL auto-commits, so there is no transaction to undo a
  partial sync — review the preview first. System databases are refused as a
  target.

## Web UI

Launch a local browser front-end over the same operations:

```bash
dbtool serve --open           # opens http://127.0.0.1:5000 in your browser
dbtool serve --port 8080      # choose a different port
```

The UI has four tabs — **Browse** (servers → databases → tables), **SQL** (run
any statement), **Clone** (server-to-server copy with strategy, exclude list,
and a live progress log), and **Jobs** (running/finished clones). It talks to a
small JSON API and reuses the exact same core code as the CLI, so behaviour is
identical.

Notes:
- **Local only.** It binds `127.0.0.1` and has **no authentication**. Do not use
  `--host 0.0.0.0` — that would expose your stored DB credentials and the
  drop/clone actions to your network with no login.
- **Passwords.** Profiles with a password in `config.yaml` (or `MYSQL_PWD`) work
  immediately. For a profile with a blank password, the UI shows a one-time
  prompt and keeps the value only in the running server's memory — it is never
  written to disk. This also means the server never blocks on an interactive
  prompt.
- **Advance security (OS verification).** Set `security_level: advance` on a
  server in `config.yaml` to make every web-UI action on it (browse, details,
  SQL, script, create/drop, clone, compare/apply) first pass the operating
  system's own user verification — Windows Hello (PIN, fingerprint, face),
  Touch ID / password on macOS (needs `pyobjc-framework-LocalAuthentication`),
  or polkit on Linux. To secure only some databases, list them under the server:
  `databases: { billing: { security_level: advance } }`. Free-form SQL on a
  server with any secured database is verified too, since SQL can reach every
  database on the server. Each action type is granted separately — browse,
  create, drop, sql, script, clone, compare, apply: the first of each asks, and
  that grant is remembered for that server/database for
  `security.reauth_seconds` (default `3600`, one hour). Confirming a browse never
  allows a drop. Set `0` to be asked on every action. The CLI does not apply this check.
- **Safe execution controls.** On the SQL, Script, Clone and Compare tabs the
  action button disables itself while running (no accidental double-submit),
  a **Stop** button cancels the work (aborts the request for a SQL query;
  requests cancellation of the background job for Script/Clone/Compare — the job
  stops at the next safe point, e.g. before the next database/table/statement,
  and a streaming clone terminates its `mysqldump`/`mysql` processes), and a
  **Reset** button clears the results and returns the tab to idle. A cancelled
  clone or partial sync may leave the target partly changed (MySQL DDL / loads
  are not transactional) — the log shows exactly how far it got.
- **Long clones.** A clone runs as a background job; the page shows a
  **tables-copied progress bar** (`N / M tables`, plus the current table) and a
  live log, and reports success/failure. Progress comes from draining
  `mysqldump --verbose` stderr on a side thread (streaming) or the copy loop
  (native/tab), so it adds nothing to the transfer time. You can close and
  reopen the Jobs tab without interrupting the copy.

## Safety notes

- `drop-db` and `clone --drop-existing` are destructive; the CLI confirms
  before proceeding unless you pass `--yes`.
- System databases (`mysql`, `information_schema`, `performance_schema`, `sys`)
  are protected from `drop-db`.
- Passwords passed to the CLI tools appear in the child process's arguments.
  On shared hosts prefer `MYSQL_PWD` or an option file for stricter secrecy.

## Reference

- MySQL CLONE plugin: https://dev.mysql.com/doc/refman/8.0/en/clone.html
- `mysqldump --tab` + `mysqlimport` bulk-load workflow.
