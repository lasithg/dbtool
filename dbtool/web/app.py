"""Flask app exposing dbtool's operations over a local web UI.

All database work is delegated to the existing core modules (basic_ops, clone,
config, connection) so the web layer and the CLI stay in lockstep.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Dict, Optional

from flask import Flask, jsonify, render_template, request

from .. import basic_ops
from ..clone import clone_database
from ..config import Config, ServerProfile, load_config
from ..run_script import run_script_on_databases
from ..schema_diff import apply_diff, generate_diff
from .jobs import Job, JobManager


class ApiError(Exception):
    """Raised to return a clean JSON error with an HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def create_app(config_path: Optional[str] = None) -> Flask:
    app = Flask(__name__)
    app.config["CONFIG_PATH"] = config_path

    cfg: Config = load_config(config_path)
    jobs = JobManager()
    # Session-only passwords for profiles whose config password is blank.
    # Never persisted; lives only in this process's memory.
    cred_store: Dict[str, str] = {}

    # ----------------------------------------------------------------- helpers
    def resolved_profile(name: str) -> ServerProfile:
        """Return a ServerProfile with a guaranteed password, or raise ApiError.

        Resolution order: config password -> MYSQL_PWD env -> in-memory store.
        This guarantees the core never falls back to an interactive getpass
        prompt (which would hang the server).
        """
        if name not in cfg.servers:
            raise ApiError(f"Unknown server '{name}'.", 404)
        profile = cfg.servers[name]
        password = profile.password or os.environ.get("MYSQL_PWD", "") or cred_store.get(name, "")
        if not password:
            raise ApiError(
                f"No password available for server '{name}'. Provide one via the "
                f"credential prompt, config.yaml, or the MYSQL_PWD environment "
                f"variable.",
                status=428,  # Precondition Required -> UI shows password prompt
            )
        return replace(profile, password=password)

    def body() -> dict:
        return request.get_json(silent=True) or {}

    @app.errorhandler(ApiError)
    def _handle_api_error(err: ApiError):
        return jsonify({"error": err.message}), err.status

    def wrap(fn):
        """Turn unexpected exceptions into JSON 500s instead of HTML pages."""
        try:
            return fn()
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"{type(exc).__name__}: {exc}"}), 500

    # -------------------------------------------------------------------- page
    @app.get("/")
    def index():
        return render_template("index.html")

    # ------------------------------------------------------------------- API
    @app.get("/api/servers")
    def api_servers():
        return jsonify([
            {
                "name": s.name,
                "host": s.host,
                "port": s.port,
                "user": s.user,
                "has_password": bool(
                    s.password or os.environ.get("MYSQL_PWD") or cred_store.get(s.name)
                ),
            }
            for s in sorted(cfg.servers.values(), key=lambda s: s.name)
        ])

    @app.post("/api/credentials")
    def api_credentials():
        data = body()
        name = data.get("server", "")
        password = data.get("password", "")
        if name not in cfg.servers:
            raise ApiError(f"Unknown server '{name}'.", 404)
        if not password:
            raise ApiError("Password must not be empty.")
        cred_store[name] = password
        return jsonify({"ok": True})

    @app.get("/api/servers/<name>/version")
    def api_version(name: str):
        return wrap(lambda: jsonify({"version": basic_ops.server_version(resolved_profile(name))}))

    @app.get("/api/servers/<name>/databases")
    def api_databases(name: str):
        def run():
            profile = resolved_profile(name)
            include_system = request.args.get("all") == "1"
            names = basic_ops.list_databases(profile, include_system=include_system)
            # Names only — cheap. Per-database stats are fetched on demand via
            # the /info endpoint when a database is selected.
            return jsonify([{"name": db} for db in names])
        return wrap(run)

    @app.get("/api/servers/<name>/databases/<db>/info")
    def api_db_info(name: str, db: str):
        return wrap(lambda: jsonify(basic_ops.database_info(resolved_profile(name), db)))

    @app.get("/api/servers/<name>/databases/<db>/tables")
    def api_tables(name: str, db: str):
        def run():
            tables = basic_ops.list_tables(resolved_profile(name), db)
            return jsonify([
                {
                    "name": t["TABLE_NAME"],
                    "engine": t.get("ENGINE"),
                    "rows": int(t.get("TABLE_ROWS") or 0),
                    "bytes": int(t.get("SIZE_BYTES") or 0),
                }
                for t in tables
            ])
        return wrap(run)

    @app.post("/api/servers/<name>/databases")
    def api_create_db(name: str):
        def run():
            data = body()
            db = (data.get("database") or "").strip()
            if not db:
                raise ApiError("Database name is required.")
            basic_ops.create_database(
                resolved_profile(name),
                db,
                charset=data.get("charset", "utf8mb4"),
                collation=data.get("collation", "utf8mb4_unicode_ci"),
            )
            return jsonify({"ok": True})
        return wrap(run)

    @app.delete("/api/servers/<name>/databases/<db>")
    def api_drop_db(name: str, db: str):
        def run():
            basic_ops.drop_database(resolved_profile(name), db)
            return jsonify({"ok": True})
        return wrap(run)

    @app.post("/api/query")
    def api_query():
        def run():
            data = body()
            server = data.get("server", "")
            sql = (data.get("sql") or "").strip()
            database = data.get("database") or None
            if not sql:
                raise ApiError("SQL statement is required.")
            columns, rows, rowcount = basic_ops.run_query(
                resolved_profile(server), sql, database
            )
            capped = rows[:1000]
            return jsonify({
                "columns": columns,
                "rows": [[(None if v is None else str(v)) for v in r] for r in capped],
                "rowcount": rowcount,
                "truncated": len(rows) > len(capped),
            })
        return wrap(run)

    @app.post("/api/clone")
    def api_clone():
        def run():
            data = body()
            source_name = data.get("source_server", "")
            target_name = data.get("target_server", "")
            source_db = (data.get("source_db") or "").strip()
            target_db = (data.get("target_db") or "").strip() or None
            strategy = data.get("strategy") or None
            drop_existing = bool(data.get("drop_existing"))
            exclude = [t.strip() for t in (data.get("exclude") or []) if t.strip()]
            if not source_db:
                raise ApiError("Source database is required.")

            # Resolve now so a missing password errors before the job starts.
            source = resolved_profile(source_name)
            target = resolved_profile(target_name)

            title = (
                f"{source_name}/{source_db} -> {target_name}/{target_db or source_db}"
            )

            def work(job: Job):
                result = clone_database(
                    source=source,
                    target=target,
                    source_db=source_db,
                    target_db=target_db,
                    defaults=cfg.clone,
                    strategy=strategy,
                    drop_existing=drop_existing,
                    reporter=job.append,
                    exclude=exclude,
                    progress=job.set_progress,
                    should_cancel=job.is_cancelled,
                )
                job.append(result.detail)
                return result.ok, result.detail

            job = jobs.start("clone", title, work)
            return jsonify({"job_id": job.id})
        return wrap(run)

    # ----------------------------------------------------------------- diff
    @app.post("/api/diff")
    def api_diff():
        def run():
            data = body()
            source = resolved_profile(data.get("source_server", ""))
            target = resolved_profile(data.get("target_server", ""))
            source_db = (data.get("source_db") or "").strip()
            target_db = (data.get("target_db") or "").strip() or source_db
            if not source_db:
                raise ApiError("Source database is required.")
            if not basic_ops.database_exists(source, source_db):
                raise ApiError(f"Source database '{source_db}' does not exist.")
            if not basic_ops.database_exists(target, target_db):
                raise ApiError(f"Target database '{target_db}' does not exist.")
            statements = generate_diff(source, source_db, target, target_db)
            return jsonify({
                "statements": [s.to_dict() for s in statements],
                "total": len(statements),
                "destructive": sum(1 for s in statements if s.destructive),
            })
        return wrap(run)

    @app.post("/api/diff/apply")
    def api_diff_apply():
        def run():
            data = body()
            source_name = data.get("source_server", "")
            target_name = data.get("target_server", "")
            source_db = (data.get("source_db") or "").strip()
            target_db = (data.get("target_db") or "").strip() or source_db
            include_destructive = bool(data.get("include_destructive"))
            if not source_db:
                raise ApiError("Source database is required.")

            source = resolved_profile(source_name)
            target = resolved_profile(target_name)

            # Re-generate server-side (never execute client-supplied SQL), then
            # filter by the destructive opt-in.
            statements = generate_diff(source, source_db, target, target_db)
            if not include_destructive:
                statements = [s for s in statements if not s.destructive]
            if not statements:
                raise ApiError("Nothing to apply for the selected change types.")

            title = f"sync {target_name}/{target_db} <- {source_name}/{source_db}"

            def work(job: Job):
                ok, detail = apply_diff(
                    target, target_db, statements,
                    reporter=job.append, progress=job.set_progress,
                    should_cancel=job.is_cancelled,
                )
                job.append(detail)
                return ok, detail

            job = jobs.start("diff-apply", title, work)
            return jsonify({"job_id": job.id, "count": len(statements)})
        return wrap(run)

    # ----------------------------------------------------------- run script
    @app.post("/api/run-script")
    def api_run_script():
        def run():
            data = body()
            server_name = data.get("server", "")
            databases = [d for d in (data.get("databases") or []) if d]
            sql = data.get("sql") or ""
            if not databases:
                raise ApiError("Select at least one database.")
            if not sql.strip():
                raise ApiError("SQL script is empty.")

            profile = resolved_profile(server_name)
            title = f"run script on {len(databases)} db(s) @ {server_name}"

            def work(job: Job):
                ok, detail, _ = run_script_on_databases(
                    profile, databases, sql,
                    reporter=job.append, progress=job.set_progress,
                    should_cancel=job.is_cancelled,
                )
                job.append(detail)
                return ok, detail

            job = jobs.start("run-script", title, work)
            return jsonify({"job_id": job.id, "databases": len(databases)})
        return wrap(run)

    @app.get("/api/jobs")
    def api_jobs():
        return jsonify(jobs.list())

    @app.get("/api/jobs/<job_id>")
    def api_job(job_id: str):
        job = jobs.get(job_id)
        if not job:
            raise ApiError("Job not found.", 404)
        return jsonify(job.to_dict())

    @app.post("/api/jobs/<job_id>/cancel")
    def api_cancel_job(job_id: str):
        job = jobs.get(job_id)
        if not job:
            raise ApiError("Job not found.", 404)
        job.cancel()
        job.append("Cancellation requested — finishing the current step, then stopping.")
        return jsonify({"ok": True})

    return app
