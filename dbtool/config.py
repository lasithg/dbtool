"""Configuration loading and server-profile resolution."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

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

    @classmethod
    def from_dict(cls, name: str, data: Dict[str, Any]) -> "ServerProfile":
        return cls(
            name=name,
            host=str(data.get("host", "127.0.0.1")),
            port=int(data.get("port", 3306)),
            user=str(data.get("user", "root")),
            password=str(data.get("password", "") or ""),
            client_path=str(data.get("client_path", "") or ""),
        )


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
    return Config(servers=servers, clone=clone, source_path=path)


def resolve_password(profile: ServerProfile) -> str:
    """Resolve a password: config value, then MYSQL_PWD env var."""
    if profile.password:
        return profile.password
    return os.environ.get("MYSQL_PWD", "")
