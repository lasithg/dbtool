"""MySQL connection helpers built on mysql-connector-python."""

from __future__ import annotations

import getpass
import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, List, Optional

import mysql.connector
from mysql.connector.abstracts import MySQLConnectionAbstract

from .config import ServerProfile, resolve_password


def _prompt_password_if_needed(profile: ServerProfile) -> str:
    pwd = resolve_password(profile)
    if pwd:
        return pwd
    return getpass.getpass(f"Password for {profile.user}@{profile.host}: ")


@contextmanager
def connect(
    profile: ServerProfile,
    database: Optional[str] = None,
    autocommit: bool = True,
) -> Iterator[MySQLConnectionAbstract]:
    """Open a connection to the given server profile as a context manager."""
    password = _prompt_password_if_needed(profile)
    conn = mysql.connector.connect(
        host=profile.host,
        port=profile.port,
        user=profile.user,
        password=password,
        database=database,
        autocommit=autocommit,
        connection_timeout=30,
        use_pure=True,
    )
    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


def client_binary(profile: ServerProfile, name: str) -> str:
    """
    Resolve the full path to a mysql client binary (mysql, mysqldump,
    mysqlimport, mysqladmin). Honours the profile's client_path, else PATH.
    """
    exe = name
    if profile.client_path:
        candidate = Path(profile.client_path) / name
        # On Windows the binaries end in .exe; shutil.which handles that.
        found = shutil.which(str(candidate)) or shutil.which(str(candidate) + ".exe")
        if found:
            return found
        # Fall back to a direct path even if which() didn't confirm it.
        for suffix in ("", ".exe"):
            p = Path(profile.client_path) / (name + suffix)
            if p.exists():
                return str(p)
    found = shutil.which(exe)
    if found:
        return found
    raise FileNotFoundError(
        f"Could not find '{name}'. Add its folder to PATH or set 'client_path' "
        f"for server '{profile.name}' in config.yaml."
    )


def base_client_args(profile: ServerProfile) -> List[str]:
    """
    Common connection args for the mysql CLI family.

    The password is intentionally NOT included here; callers pass it to the
    child process via the MYSQL_PWD environment variable (see child_env) so it
    never appears on the command line / process list.
    """
    return [
        f"--host={profile.host}",
        f"--port={profile.port}",
        f"--user={profile.user}",
    ]


def child_env(password: str) -> dict:
    """Environment for a mysql client subprocess with the password supplied
    via MYSQL_PWD (avoids the 'password on the command line is insecure'
    warning and keeps the secret out of the process list)."""
    import os

    env = dict(os.environ)
    env["MYSQL_PWD"] = password or ""
    return env
