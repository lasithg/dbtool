"""Configuration loading and server-profile resolution."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, FrozenSet, Optional

import yaml


@dataclass
class ServerProfile:
    """Connection details for a single MySQL server."""

    name: str
    host: str = "127.0.0.1"
    port: int = 3306
    user: str = "root"
    password: str = ""
    client_path: str = ""
    # "advance" -> every action on this server needs OS user verification.
    security_level: str = "standard"
    # Databases that need OS user verification even when the server is standard.
    secure_databases: FrozenSet[str] = frozenset()

    @classmethod
    def from_dict(cls, name: str, data: Dict[str, Any]) -> "ServerProfile":
        secure = set()
        for db, opts in (data.get("databases") or {}).items():
            if _security_level(f"servers.{name}.databases.{db}", (opts or {}).get("security_level")) == ADVANCE:
                secure.add(str(db))
        return cls(
            name=name,
            host=str(data.get("host", "127.0.0.1")),
            port=int(data.get("port", 3306)),
            user=str(data.get("user", "root")),
            password=str(data.get("password", "") or ""),
            client_path=str(data.get("client_path", "") or ""),
            security_level=_security_level(f"servers.{name}", data.get("security_level")),
            secure_databases=frozenset(secure),
        )

    @property
    def is_advance(self) -> bool:
        return self.security_level == ADVANCE

    def needs_verification(self, database: Optional[str] = None) -> bool:
        """True if an action on this server (optionally scoped to one database)
        must pass OS user verification."""
        if self.is_advance:
            return True
        return database is not None and database in self.secure_databases

    @property
    def has_secure_databases(self) -> bool:
        return self.is_advance or bool(self.secure_databases)


DEFAULT_REAUTH_SECONDS = 3600


def _reauth_seconds(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_REAUTH_SECONDS
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        raise ValueError(f"Invalid security.reauth_seconds '{value}': use a whole number of seconds.")


STANDARD = "standard"
ADVANCE = "advance"


def _security_level(where: str, value: Any) -> str:
    level = str(value or STANDARD).strip().lower()
    if level not in (STANDARD, ADVANCE):
        raise ValueError(
            f"Invalid security_level '{value}' at {where}: use 'standard' or 'advance'."
        )
    return level


@dataclass
class CloneDefaults:
    strategy: str = "streaming"
    single_transaction: bool = True
    quick: bool = True
    compress: bool = True
    batch_size: int = 5000

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CloneDefaults":
        data = data or {}
        return cls(
            strategy=str(data.get("strategy", "streaming")),
            single_transaction=bool(data.get("single_transaction", True)),
            quick=bool(data.get("quick", True)),
            compress=bool(data.get("compress", True)),
            batch_size=int(data.get("batch_size", 5000)),
        )


@dataclass
class Config:
    servers: Dict[str, ServerProfile] = field(default_factory=dict)
    clone: CloneDefaults = field(default_factory=CloneDefaults)
    source_path: Optional[Path] = None
    # Seconds a successful OS verification is remembered (0 = every action).
    security_reauth_seconds: int = DEFAULT_REAUTH_SECONDS

    def get_server(self, name: str) -> ServerProfile:
        if name not in self.servers:
            available = ", ".join(sorted(self.servers)) or "(none)"
            raise KeyError(
                f"Server profile '{name}' not found in config. Available: {available}"
            )
        return self.servers[name]


DEFAULT_CONFIG_NAMES = ("config.yaml", "config.yml")


def find_config(explicit: Optional[str] = None) -> Optional[Path]:
    """Locate a config file: explicit path, then CWD defaults."""
    if explicit:
        p = Path(explicit)
        if not p.exists():
            raise FileNotFoundError(f"Config file not found: {p}")
        return p
    for name in DEFAULT_CONFIG_NAMES:
        p = Path.cwd() / name
        if p.exists():
            return p
    return None


def load_config(explicit: Optional[str] = None) -> Config:
    """Load configuration from YAML, or return an empty config if none exists."""
    path = find_config(explicit)
    if path is None:
        return Config()

    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    servers = {
        name: ServerProfile.from_dict(name, data or {})
        for name, data in (raw.get("servers") or {}).items()
    }
    clone = CloneDefaults.from_dict(raw.get("clone") or {})
    security = raw.get("security") or {}
    return Config(
        servers=servers, clone=clone, source_path=path,
        security_reauth_seconds=_reauth_seconds(security.get("reauth_seconds")),
    )


def resolve_password(profile: ServerProfile) -> str:
    """Resolve a password: config value, then MYSQL_PWD env var."""
    if profile.password:
        return profile.password
    return os.environ.get("MYSQL_PWD", "")
