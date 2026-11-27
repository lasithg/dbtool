"""Command-line interface for dbtool."""

from __future__ import annotations

import sys
from typing import Optional

import click
from rich.console import Console
from rich.table import Table

from . import __version__, basic_ops
from .clone import clone_database
from .config import Config, load_config
from .run_script import run_script_on_databases
from .schema_diff import apply_diff, generate_diff, render_script
from .utils import human_bytes

console = Console()
err_console = Console(stderr=True, style="bold red")


def _load(ctx) -> Config:
    return ctx.obj["config"]


def _fail(msg: str) -> None:
    err_console.print(f"Error: {msg}")
    sys.exit(1)


@click.group()
@click.option(
    "--config", "-c", "config_path", default=None,
    help="Path to config file (default: ./config.yaml).",
)
@click.version_option(__version__, prog_name="dbtool")
@click.pass_context
def cli(ctx: click.Context, config_path: Optional[str]) -> None:
    """MySQL database manipulation & server-to-server copy tool."""
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path
    try:
        ctx.obj["config"] = load_config(config_path)
    except (FileNotFoundError, Exception) as exc:  # noqa: BLE001
        _fail(str(exc))


# --------------------------------------------------------------------------- #
# Inspection commands
# --------------------------------------------------------------------------- #
@cli.command("servers")
@click.pass_context
def servers_cmd(ctx: click.Context) -> None:
    """List configured server profiles."""
    cfg = _load(ctx)
    if not cfg.servers:
        console.print("No servers configured. Copy config.example.yaml to config.yaml.")
        return
    table = Table(title="Configured servers")
    table.add_column("Name", style="cyan")
    table.add_column("Host")
    table.add_column("Port")
    table.add_column("User")
    for name, s in sorted(cfg.servers.items()):
        table.add_row(name, s.host, str(s.port), s.user)
    console.print(table)


@cli.command("ping")
@click.argument("server")
@click.pass_context
def ping_cmd(ctx: click.Context, server: str) -> None:
    """Test connectivity to SERVER and show its version."""
    cfg = _load(ctx)
    try:
        profile = cfg.get_server(server)
        version = basic_ops.server_version(profile)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))
    console.print(f"[green]OK[/green] {profile.user}@{profile.host}:{profile.port} "
                  f"-> MySQL {version}")


@cli.command("list-dbs")
@click.argument("server")
@click.option("--all", "include_system", is_flag=True, help="Include system databases.")
@click.pass_context
def list_dbs_cmd(ctx: click.Context, server: str, include_system: bool) -> None:
    """List databases on SERVER."""
    cfg = _load(ctx)
    try:
        profile = cfg.get_server(server)
        names = basic_ops.list_databases(profile, include_system=include_system)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))

    table = Table(title=f"Databases on '{server}'")
    table.add_column("Database", style="cyan")
    for name in names:
        table.add_row(name)
    console.print(table)
    console.print(
        f"[dim]{len(names)} database(s). Use 'dbtool db-info {server} <database>' "
        f"for row counts, size and table details.[/dim]"
    )


@cli.command("db-info")
@click.argument("server")
@click.argument("database")
@click.pass_context
def db_info_cmd(ctx: click.Context, server: str, database: str) -> None:
    """Show detailed info for DATABASE on SERVER (rows, size, tables, ...)."""
    cfg = _load(ctx)
    try:
        profile = cfg.get_server(server)
        info = basic_ops.database_info(profile, database)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))

    table = Table(title=f"{server}/{database}", show_header=False)
    table.add_column("Field", style="cyan", no_wrap=True)
    table.add_column("Value")
    table.add_row("Tables", f"{info['table_count']:,}")
    table.add_row("Views", f"{info['view_count']:,}")
    table.add_row("Rows (approx)", f"{info['total_rows']:,}")
    table.add_row("Total size", human_bytes(info["total_bytes"]))
    table.add_row("  Data", human_bytes(info["data_bytes"]))
    table.add_row("  Indexes", human_bytes(info["index_bytes"]))
    table.add_row("Charset", info["charset"] or "-")
    table.add_row("Collation", info["collation"] or "-")
    if info["engines"]:
        engines = ", ".join(f"{eng} ({cnt})" for eng, cnt in info["engines"].items())
        table.add_row("Engines", engines)
    console.print(table)


@cli.command("list-tables")
@click.argument("server")
@click.argument("database")
@click.pass_context
def list_tables_cmd(ctx: click.Context, server: str, database: str) -> None:
    """List tables in DATABASE on SERVER."""
    cfg = _load(ctx)
    try:
        profile = cfg.get_server(server)
        tables = basic_ops.list_tables(profile, database)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))

    table = Table(title=f"{server}/{database}")
    table.add_column("Table", style="cyan")
    table.add_column("Engine")
    table.add_column("Rows (approx)", justify="right")
    table.add_column("Size", justify="right")
    for t in tables:
        table.add_row(
            t["TABLE_NAME"],
            t.get("ENGINE") or "-",
            f"{int(t.get('TABLE_ROWS') or 0):,}",
            human_bytes(int(t.get("SIZE_BYTES") or 0)),
        )
    console.print(table)


# --------------------------------------------------------------------------- #
# Mutation commands
# --------------------------------------------------------------------------- #
@cli.command("create-db")
@click.argument("server")
@click.argument("database")
@click.option("--charset", default="utf8mb4", show_default=True)
@click.option("--collation", default="utf8mb4_unicode_ci", show_default=True)
@click.pass_context
def create_db_cmd(ctx, server, database, charset, collation) -> None:
    """Create DATABASE on SERVER."""
    cfg = _load(ctx)
    try:
        profile = cfg.get_server(server)
        basic_ops.create_database(profile, database, charset, collation)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))
    console.print(f"[green]Created[/green] database '{database}' on '{server}'.")


@cli.command("drop-db")
@click.argument("server")
@click.argument("database")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
@click.pass_context
def drop_db_cmd(ctx, server, database, yes) -> None:
    """Drop DATABASE on SERVER (irreversible)."""
    cfg = _load(ctx)
    if not yes:
        click.confirm(
            f"Permanently DROP database '{database}' on '{server}'?", abort=True
        )
    try:
        profile = cfg.get_server(server)
        basic_ops.drop_database(profile, database)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))
    console.print(f"[yellow]Dropped[/yellow] database '{database}' on '{server}'.")


@cli.command("query")
@click.argument("server")
@click.argument("sql")
@click.option("--database", "-d", default=None, help="Database context for the query.")
@click.pass_context
def query_cmd(ctx, server, sql, database) -> None:
    """Run an arbitrary SQL statement on SERVER."""
    cfg = _load(ctx)
    try:
        profile = cfg.get_server(server)
        columns, rows, rowcount = basic_ops.run_query(profile, sql, database)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))

    if columns:
        table = Table()
        for col in columns:
            table.add_column(str(col))
        for row in rows[:1000]:
            table.add_row(*[("NULL" if v is None else str(v)) for v in row])
        console.print(table)
        if len(rows) > 1000:
            console.print(f"... {len(rows) - 1000:,} more rows not shown.")
        console.print(f"[green]{rowcount:,}[/green] row(s).")
    else:
        console.print(f"[green]OK[/green] — {rowcount:,} row(s) affected.")


# --------------------------------------------------------------------------- #
# The headline feature: clone / copy
# --------------------------------------------------------------------------- #
@cli.command("clone")
@click.argument("source_server")
@click.argument("source_db")
@click.argument("target_server")
@click.argument("target_db", required=False, default=None)
@click.option(
    "--strategy", type=click.Choice(["streaming", "tab", "native"]), default=None,
    help="Copy strategy (overrides config default).",
)
@click.option("--drop-existing", is_flag=True,
              help="Drop the target database first if it exists.")
@click.option("--dump-dir", default=None,
              help="[tab] Directory for intermediate dump files.")
@click.option("--keep-files", is_flag=True,
              help="[tab] Keep intermediate dump files after import.")
@click.option("--exclude", "-x", "exclude", multiple=True,
              help="Table to exclude from the copy (structure + data). "
                   "Repeatable, and accepts comma-separated names. "
                   "E.g. -x logs -x audit_trail  or  --exclude logs,sessions")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
@click.pass_context
def clone_cmd(
    ctx, source_server, source_db, target_server, target_db,
    strategy, drop_existing, dump_dir, keep_files, exclude, yes,
) -> None:
    """
    Copy SOURCE_DB from SOURCE_SERVER to TARGET_SERVER.

    TARGET_DB defaults to the same name as SOURCE_DB.

    Example:

        dbtool clone prod appdb staging

        dbtool clone prod appdb staging appdb_copy --strategy tab --drop-existing

        dbtool clone prod appdb staging -x logs -x audit_trail --drop-existing
    """
    cfg = _load(ctx)
    try:
        source = cfg.get_server(source_server)
        target = cfg.get_server(target_server)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))

    # Normalise excludes: allow both repeated flags and comma-separated values.
    exclude_list = [
        name.strip()
        for item in exclude
        for name in item.split(",")
        if name.strip()
    ]

    dest_db = target_db or source_db
    if not yes:
        click.confirm(
            f"Clone '{source_server}/{source_db}' -> "
            f"'{target_server}/{dest_db}'"
            + (" (dropping existing target)" if drop_existing else "")
            + (f" (excluding {len(exclude_list)} table(s))" if exclude_list else "")
            + "?",
            abort=True,
        )

    def report(msg: str) -> None:
        console.print(msg)

    result = clone_database(
        source=source,
        target=target,
        source_db=source_db,
        target_db=target_db,
        defaults=cfg.clone,
        strategy=strategy,
        drop_existing=drop_existing,
        reporter=report,
        exclude=exclude_list,
        dump_dir=dump_dir,
        keep_files=keep_files,
    )

    if result.ok:
        console.print(
            f"[bold green]✓ Clone succeeded[/bold green] "
            f"({result.strategy}): {result.detail}"
        )
    else:
        _fail(f"Clone failed ({result.strategy}): {result.detail}")


# --------------------------------------------------------------------------- #
# Run a script across databases
# --------------------------------------------------------------------------- #
@cli.command("run-script")
@click.argument("server")
@click.argument("sql", required=False, default=None)
@click.option("--file", "-f", "file_path", type=click.Path(exists=True, dir_okay=False),
              help="Read the SQL script from a file instead of the SQL argument.")
@click.option("--db", "-d", "dbs", multiple=True,
              help="Target database (repeatable). Omit with --all for every user DB.")
@click.option("--all", "all_dbs", is_flag=True, help="Run on all user databases.")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
@click.pass_context
def run_script_cmd(ctx, server, sql, file_path, dbs, all_dbs, yes) -> None:
    """Run a SQL script/file against one or more databases on SERVER.

    Examples:

        dbtool run-script prod "ALTER TABLE t ADD COLUMN x INT" -d a -d b

        dbtool run-script prod -f migration.sql --all
    """
    cfg = _load(ctx)
    try:
        profile = cfg.get_server(server)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))

    if file_path:
        with open(file_path, "r", encoding="utf-8") as fh:
            sql_text = fh.read()
    elif sql:
        sql_text = sql
    else:
        _fail("Provide SQL as an argument or with --file.")

    try:
        if all_dbs:
            databases = basic_ops.list_databases(profile)
        else:
            databases = list(dbs)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))
    if not databases:
        _fail("No databases selected. Use --db <name> (repeatable) or --all.")

    if not yes:
        click.confirm(
            f"Run the script on {len(databases)} database(s) on '{server}'?",
            abort=True,
        )

    ok, detail, results = run_script_on_databases(
        profile, databases, sql_text,
        reporter=lambda m: console.print(f"[dim]{m}[/dim]"),
    )
    for r in results:
        if r.ok:
            console.print(f"[green]✓[/green] {r.database}")
        else:
            console.print(f"[red]✗[/red] {r.database}: {r.error}")
    if ok:
        console.print(f"[bold green]{detail}[/bold green]")
    else:
        _fail(detail)


# --------------------------------------------------------------------------- #
# Schema diff
# --------------------------------------------------------------------------- #
@cli.command("diff")
@click.argument("source_server")
@click.argument("source_db")
@click.argument("target_server")
@click.argument("target_db", required=False, default=None)
@click.option("--apply", "do_apply", is_flag=True,
              help="Run the generated DDL on the target (asks to confirm).")
@click.option("--include-destructive", is_flag=True,
              help="Also include/run DROP statements (destructive).")
@click.option("--idempotent", "-i", "idempotent", is_flag=True,
              help="Print a self-contained, re-runnable, FK-safe script "
                   "(IF [NOT] EXISTS + information_schema guards). Good for "
                   "deploying the output by hand.")
@click.option("--yes", is_flag=True, help="Skip confirmation when applying.")
@click.pass_context
def diff_cmd(ctx, source_server, source_db, target_server, target_db,
             do_apply, include_destructive, idempotent, yes) -> None:
    """Show the SQL needed on TARGET to match SOURCE's schema.

    Compares tables, columns and indexes. With --apply, runs the DDL on the
    target (destructive DROPs only with --include-destructive). With
    --idempotent, prints a re-runnable, FK-safe script for hand deployment.
    """
    cfg = _load(ctx)
    try:
        source = cfg.get_server(source_server)
        target = cfg.get_server(target_server)
        dest_db = target_db or source_db
        statements = generate_diff(source, source_db, target, dest_db)
    except Exception as exc:  # noqa: BLE001
        _fail(str(exc))

    if not include_destructive:
        statements = [s for s in statements if not s.destructive]

    if not statements:
        console.print("[green]Target already matches source[/green] "
                      "(for the selected change types).")
        return

    if idempotent:
        # Plain text (no color) so it can be piped straight to a .sql file.
        print(render_script(statements))
    else:
        for s in statements:
            style = "red" if s.destructive else "cyan"
            console.print(f"[{style}]{s.sql};[/{style}]")
        destructive_n = sum(1 for s in statements if s.destructive)
        console.print(
            f"[dim]{len(statements)} statement(s), {destructive_n} destructive.[/dim]"
        )

    if not do_apply:
        if not idempotent:
            console.print("[dim]Re-run with --apply to execute, or "
                          "--idempotent for a hand-deployable script.[/dim]")
        return

    if not yes:
        click.confirm(
            f"Run {len(statements)} statement(s) on '{target_server}/{dest_db}'?",
            abort=True,
        )
    ok, detail = apply_diff(
        target, dest_db, statements, reporter=lambda m: console.print(f"[dim]{m}[/dim]")
    )
    if ok:
        console.print(f"[bold green]✓ {detail}[/bold green]")
    else:
        _fail(detail)


# --------------------------------------------------------------------------- #
# Web UI
# --------------------------------------------------------------------------- #
@cli.command("serve")
@click.option("--host", default="127.0.0.1", show_default=True,
              help="Interface to bind. Keep 127.0.0.1 for local-only use.")
@click.option("--port", default=5000, show_default=True, type=int)
@click.option("--debug", is_flag=True, help="Enable Flask debug mode (dev only).")
@click.option("--open", "open_browser", is_flag=True, help="Open the UI in a browser.")
@click.pass_context
def serve_cmd(ctx, host, port, debug, open_browser) -> None:
    """Launch the local web UI."""
    try:
        from .web.app import create_app
    except ImportError as exc:  # noqa: BLE001
        _fail(f"Web UI needs Flask. Install it with: pip install flask  ({exc})")

    config_path = ctx.obj.get("config_path")
    app = create_app(config_path)

    url = f"http://{host}:{port}"
    console.print(f"[bold green]dbtool web[/bold green] running at [cyan]{url}[/cyan]")
    if host not in ("127.0.0.1", "localhost"):
        console.print(
            "[yellow]Warning:[/yellow] binding to a non-local address exposes stored "
            "DB credentials and destructive actions with no authentication."
        )
    if open_browser:
        import threading
        import webbrowser
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    # threaded=True so background clone jobs and API calls run concurrently.
    app.run(host=host, port=port, debug=debug, threaded=True, use_reloader=False)


def main() -> None:
    cli(obj={})


if __name__ == "__main__":
    main()
